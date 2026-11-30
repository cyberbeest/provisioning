package main

import (
	"image"
	"image/color"
	"image/draw"
	"time"

	"github.com/jezek/xgb"
	"github.com/jezek/xgb/xproto"
	"gopanel/gfx"
)

// popup is a small card window above the panel (calendar, volume slider): an
// override-redirect window with pointer and keyboard grabs, so a click outside or
// Esc dismisses it. One at a time, driven from the main goroutine.
type popup struct {
	win     xproto.Window
	x, y    int
	w, h    int
	paint   func(img *image.RGBA)     // draw the content on the pre-filled card
	press   func(x, y, btn int)       // local coordinates
	motion  func(x, y int, held bool) // pointer moved; held = button 1 down
	release func()                    // button released
	key     func(code xproto.Keycode) // evdev code + 8
	closed  func()                    // called when the popup goes away
	tipAt   func(x, y int) string     // optional tooltip text for the pointer position ("" = none)
	mx, my  int                       // last pointer position, local
	refresh func()                    // something outside changed (see popupRefresh): rebuild if the content is stale
}

// popupRefresh asks the main goroutine to let the open popup check whether it is
// still up to date (the volume popup hides or shows its microphone section).
var popupRefresh = make(chan struct{}, 1)

// popupTipC fires when the pointer has rested on the open popup for a moment.
var (
	popupTipC     = make(chan struct{}, 1)
	popupTipTimer *time.Timer
	popupTip      *tooltip
)

func popupTipHide() {
	if popupTipTimer != nil {
		popupTipTimer.Stop()
	}
	if popupTip != nil {
		popupTip.hide()
	}
}

// popupTipShow runs on the main goroutine when popupTipC fires.
func popupTipShow() {
	p := curPop
	if p == nil || p.tipAt == nil {
		return
	}
	txt := p.tipAt(p.mx, p.my)
	if txt == "" {
		return
	}
	if popupTip == nil {
		popupTip = newTooltip(xc, xscr, xgc)
	}
	popupTip.lift = p.h + 2
	popupTip.show(nil, txt, p.x+p.mx-monX)
}

var (
	curPop *popup
	xscr   *xproto.ScreenInfo
	xgc    xproto.Gcontext
)

// openPopup shows p centred above anchorX (screen coordinates), replacing any popup.
func openPopup(p *popup, anchorX int) {
	closePopup()
	p.x = min(max(monX+anchorX-p.w/2, monX), monX+monW-p.w)
	p.y = monY + monH - panelH - p.h - 2
	p.win, _ = xproto.NewWindowId(xc)
	xproto.CreateWindow(xc, xscr.RootDepth, p.win, xroot, int16(p.x), int16(p.y), uint16(p.w), uint16(p.h), 0,
		xproto.WindowClassInputOutput, xscr.RootVisual,
		xproto.CwOverrideRedirect|xproto.CwEventMask, []uint32{1, xproto.EventMaskExposure})
	xproto.MapWindow(xc, p.win)
	curPop = p
	p.repaint()
	xproto.GrabPointer(xc, false, p.win, xproto.EventMaskButtonPress|xproto.EventMaskButtonRelease|xproto.EventMaskPointerMotion,
		xproto.GrabModeAsync, xproto.GrabModeAsync, xproto.WindowNone, xproto.CursorNone, xproto.TimeCurrentTime)
	xproto.GrabKeyboard(xc, false, p.win, xproto.TimeCurrentTime, xproto.GrabModeAsync, xproto.GrabModeAsync)
}

func closePopup() {
	p := curPop
	if p == nil {
		return
	}
	curPop = nil
	popupTipHide()
	xproto.UngrabPointer(xc, xproto.TimeCurrentTime)
	xproto.UngrabKeyboard(xc, xproto.TimeCurrentTime)
	xproto.DestroyWindow(xc, p.win)
	if p.closed != nil {
		p.closed()
	}
}

func (p *popup) repaint() {
	img := image.NewRGBA(image.Rect(0, 0, p.w, p.h))
	draw.Draw(img, img.Bounds(), image.NewUniform(menuBg), image.Point{}, draw.Src)
	b := image.NewUniform(menuBorder)
	draw.Draw(img, image.Rect(0, 0, p.w, 1), b, image.Point{}, draw.Src)
	draw.Draw(img, image.Rect(0, p.h-1, p.w, p.h), b, image.Point{}, draw.Src)
	draw.Draw(img, image.Rect(0, 0, 1, p.h), b, image.Point{}, draw.Src)
	draw.Draw(img, image.Rect(p.w-1, 0, p.w, p.h), b, image.Point{}, draw.Src)
	p.paint(img)
	buf := make([]byte, p.w*p.h*4)
	for i := 0; i < p.w*p.h; i++ {
		px := img.Pix[i*4:]
		buf[i*4], buf[i*4+1], buf[i*4+2] = px[2], px[1], px[0]
	}
	putBGRX(xc, xproto.Drawable(p.win), xgc, xscr.RootDepth, 0, 0, p.w, p.h, buf)
}

// popupHandle consumes events while a popup is open.
func popupHandle(ev xgb.Event) bool {
	p := curPop
	if p == nil {
		return false
	}
	switch e := ev.(type) {
	case xproto.ExposeEvent:
		if e.Window == p.win && e.Count == 0 {
			p.repaint()
			return true
		}
	case xproto.MotionNotifyEvent:
		p.mx, p.my = int(e.RootX)-p.x, int(e.RootY)-p.y
		if p.tipAt != nil {
			popupTipHide()
			if !(e.State&xproto.ButtonMask1 != 0) {
				popupTipTimer = time.AfterFunc(500*time.Millisecond, func() {
					select {
					case popupTipC <- struct{}{}:
					default:
					}
				})
			}
		}
		if p.motion != nil {
			p.motion(int(e.RootX)-p.x, int(e.RootY)-p.y, e.State&xproto.ButtonMask1 != 0)
		}
		return true
	case xproto.ButtonPressEvent:
		x, y := int(e.RootX)-p.x, int(e.RootY)-p.y
		if x < 0 || y < 0 || x >= p.w || y >= p.h {
			closePopup() // click outside
			return true
		}
		if p.press != nil {
			p.press(x, y, int(e.Detail))
		}
		return true
	case xproto.ButtonReleaseEvent:
		if p.release != nil {
			p.release()
		}
		return true
	case xproto.KeyPressEvent:
		if e.Detail == 9 { // Esc
			closePopup()
		} else if p.key != nil {
			p.key(e.Detail)
		}
		return true
	}
	return false
}

func textW(s string) int { return gfx.Measure(spansFor(s, menuInk), labelPx).W }

func fillRect(img *image.RGBA, r image.Rectangle, c color.RGBA) {
	draw.Draw(img, r, image.NewUniform(c), image.Point{}, draw.Src)
}
