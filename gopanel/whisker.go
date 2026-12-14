package main

import (
	"context"
	"encoding/json"
	"fmt"
	"image"
	"image/color"
	"image/draw"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
	"unicode"

	"github.com/jezek/xgb"
	"github.com/jezek/xgb/xproto"
	"gopanel/appmenu"
	"gopanel/gfx"
)

// Whisker-style application menu: header with user and session buttons, search box,
// application list on the left, categories on the right.

const (
	whW, whH     = 600, 650
	whHeaderH    = 52
	whSearchY    = 56
	whSearchH    = 32
	whListTop    = 96
	whListBottom = whH - 8
	whListX      = 8
	whListW      = 402
	whCatX       = 416
	whCatW       = 176
	whAppRowH    = 40
	whHeadRowH   = 26                     // section header of a pane (Recently Used / Favorites in Quickstart)
	whCatHover   = 300 * time.Millisecond // how long the pointer must rest on a category before it opens
	whFactMin    = 0.60                   // matcher score a factbook answer needs
	whAppMin     = 0.65                   // matcher score an app needs to be offered by meaning ("take a screenshot")
	whCmdMin     = 0.80                   // matcher score a command needs to appear among the search results
	whCatRowH    = 34
	whAppIcon    = 32
	whWxX        = 340 // left edge of the weather readout in the header
	whCatIcon    = 22
)

var (
	whBg      = color.RGBA{0xf6, 0xf5, 0xf4, 255}
	whBorder  = color.RGBA{0xb4, 0xb2, 0xae, 255}
	whListBg  = color.RGBA{255, 255, 255, 255}
	whSel     = color.RGBA{0xd8, 0xd5, 0xd0, 255}
	whHover   = color.RGBA{0xe6, 0xe4, 0xe1, 255}
	whFocus   = color.RGBA{0x35, 0x84, 0xe4, 255}
	whInk     = color.RGBA{0, 0, 0, 255}
	whDim     = color.RGBA{0x88, 0x88, 0x88, 255}
	whSepLine = color.RGBA{0xcf, 0xcd, 0xc9, 255}
)

// special categories in front of the real ones
const (
	catQuick = iota // Recently Used on top, Favorites below, each half the height with its own scrollbar
	catCmds         // every Butler command
	catAll
	catFirstReal
)

type whisker struct {
	appsLoaded time.Time // applications-dir mtime the menu data was built from
	c          *xgb.Conn
	scr        *xproto.ScreenInfo
	gc         xproto.Gcontext

	win    xproto.Window
	back   xproto.Pixmap // off-screen copy of the window: paints go here, then one CopyArea
	x, y   int
	isOpen bool

	cats   []*appmenu.Category
	all    []*appmenu.Entry
	byID   map[string]*appmenu.Entry
	loaded bool

	favIDs, recentIDs            []string
	recentLoaded                 bool // recentIDs was read from recentFile (else a note would overwrite the file)
	catIdx                       int
	query                        []rune
	qpos, qanc                   int    // caret and selection anchor in query (equal: nothing selected)
	rows                         []wrow // what the app pane shows (apps, commands, section headers)
	tops                         []int  // tops[i] = y of row i in the list; tops[len(rows)] = total height
	userSel                      bool   // the selection was moved on purpose (keys/hover): keep it when results change
	bc                           *butlerClient
	bseq                         int           // sequence number of the last matcher request
	hits                         []butlerHit   // matcher results for the current query
	allCmds                      []butlerHit   // the whole command catalog (Commands page)
	scoredApps                   []scoredEntry // app search results for the current query
	confirmID                    string        // command waiting for a second Enter
	ranID, ranMsg                string        // last command run from the open menu and the server's answer
	ranOK                        bool
	valueHit                     *butlerHit // a command that is asking for a number, and what was typed so far
	valueBuf                     []rune
	ranAt                        time.Time
	caretOn                      bool // text caret of the search box is in its visible phase
	blinkTok                     int  // identifies the running blink timer chain
	listPending                  bool // the query changed, the list does not show it yet
	listTok                      int
	catToken                     int  // identifies the pending hover-open of a category
	dragging                     bool // the scrollbar thumb of pane dragPane is held
	dragPane, dragOff, dragY     int  // dragOff: where in the thumb it was grabbed; dragY: latest pointer y
	dragAt                       time.Time
	dragTimer                    bool
	panes                        []pane // the app list is one pane, or two stacked halves in Quickstart
	catScroll                    int
	hoverRow, hoverCat, hoverBtn int
	selRow                       int         // keyboard selection in the app list
	ctx                          *whiskerCtx // right-click menu of an app row, drawn inside the window

	icons    map[string]*image.RGBA
	userName string
	avatar   *image.RGBA
	btnIcons [2]*image.RGBA
	keymap   []xproto.Keysym
	kpc      int // keysyms per keycode
	minKC    xproto.Keycode
	cfg      map[string][]string

	kbGrabbed  bool             // the keyboard grab succeeded (it fails while Super is held and the shortcut daemon's grab is active); retried on the caret blink
	superArmed bool             // Super was released since opening, so pressing it again closes the menu
	superRel   xproto.Timestamp // time of the last Super release (auto-repeat sends release+press with equal times)
}

type rowKind int

const (
	rowApp rowKind = iota
	rowCmd
	rowHelp // a symptom the matcher knows: an explanation and one action to run with Enter
	rowFact // a factbook answer: the question was a question, not a command
)

// pane is a vertically scrolling part of the app list: rows [from,to) under an optional title.
type pane struct {
	title, empty string // empty: what to show when it has no rows
	y, h         int    // position and size inside the list area
	from, to     int
	scroll       int
}

func (p pane) cy() int { // top of the rows
	if p.title == "" {
		return p.y
	}
	return p.y + whHeadRowH
}

func (p pane) ch() int { return p.y + p.h - p.cy() }

type wrow struct {
	kind  rowKind
	e     *appmenu.Entry // rowApp
	hit   *butlerHit     // rowCmd, rowFact
	lines []string       // rowFact: the answer, wrapped
}

func (r wrow) height() int {
	switch r.kind {
	case rowFact:
		return 30 + 17*len(r.lines)
	case rowHelp:
		return 36 + 17*len(r.lines)
	}
	return whAppRowH
}

func (r wrow) key() string {
	switch r.kind {
	case rowApp:
		return "app:" + r.e.ID
	case rowCmd, rowHelp:
		return "cmd:" + r.hit.ID
	case rowFact:
		return "fact:" + r.hit.ID
	}
	return ""
}

type scoredEntry struct {
	e *appmenu.Entry
	s int
}

func newWhisker(c *xgb.Conn, scr *xproto.ScreenInfo, gc xproto.Gcontext) *whisker {
	w := &whisker{c: c, scr: scr, gc: gc, icons: map[string]*image.RGBA{}, hoverRow: -1, hoverCat: -1, hoverBtn: -1, selRow: -1}
	if u, err := user.Current(); err == nil {
		w.userName = u.Username
	}
	return w
}

type whiskerData struct {
	cats []*appmenu.Category
	all  []*appmenu.Entry
}

// preload runs off the main goroutine at startup: it builds the menu and resolves every
// icon path (filling the disk cache), so the first open is quick.
func preloadWhisker(out chan<- whiskerData) {
	cats, all, err := appmenu.Load()
	if err != nil {
		return
	}
	for _, e := range all {
		findIcons(e.Icon, whAppIcon)
	}
	for _, c := range cats {
		findIcons(c.Icon, whCatIcon)
	}
	FlushIconCache()
	out <- whiskerData{cats, all}
}

func (w *whisker) loadData() {
	cats, all, err := appmenu.Load()
	if err != nil {
		return
	}
	w.setData(whiskerData{cats, all})
}

func (w *whisker) setData(d whiskerData) {
	cats, all := d.cats, d.all
	w.cats, w.all, w.loaded = cats, all, true
	if w.appsLoaded.IsZero() {
		w.appsLoaded = appsStamp()
	}
	w.byID = map[string]*appmenu.Entry{}
	for _, e := range all {
		w.byID[e.ID] = e
	}
	go writeAppCatalog(all)
}

// writeAppCatalog hands the installed apps to Butler (names and descriptions only, never a command line)
// so a question like "take a screenshot" can find an app by meaning. Butler notices a changed file by itself.
func writeAppCatalog(all []*appmenu.Entry) {
	type app struct {
		ID    string   `json:"id"`
		Texts []string `json:"texts"`
	}
	var list []app
	for _, e := range all {
		var texts []string
		for _, t := range append([]string{e.Name, e.GenericName, e.Comment}, e.Keywords...) {
			if t = strings.TrimSpace(t); t != "" {
				texts = append(texts, t)
			}
		}
		list = append(list, app{e.ID, texts})
	}
	data, err := json.Marshal(list)
	home, herr := os.UserHomeDir()
	if err != nil || herr != nil {
		return
	}
	dir := filepath.Join(home, ".cache", "cyberbeest", "butler")
	path := filepath.Join(dir, "apps.json")
	if old, err := os.ReadFile(path); err == nil && string(old) == string(data) {
		return
	}
	os.MkdirAll(dir, 0o700)
	if os.WriteFile(path+".tmp", data, 0o600) == nil {
		os.Rename(path+".tmp", path)
	}
}

func (w *whisker) icon(name string, size int) *image.RGBA {
	key := name + "@" + string(rune('0'+size/8))
	if im, ok := w.icons[key]; ok {
		return im
	}
	var im *image.RGBA
	if name != "" {
		if filepath.IsAbs(name) || len(findIcons(name, size)) > 0 {
			im = loadIconSized(name, size)
		}
	}
	if im == nil {
		im = loadIconSized("application-x-executable", size)
	}
	w.icons[key] = im
	return im
}

// xfconf property helpers (whisker settings live in xfce4-panel's channel).
func (w *whisker) prop(name string) []string { return w.cfg["/plugins/plugin-"+whiskerID+"/"+name] }

var whiskerID = "201"

func (w *whisker) refreshConfig() {
	w.cfg = xfconfAll()
	w.favIDs = w.prop("favorites")
	w.recentIDs = w.loadRecent()
}

// recentFile holds the Recently Used list. It lives outside xfce4-panel's xfconf channel, which
// updates rewrite (wiping the list); nothing in provisioning touches this file.
func recentFile() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".local/share/gopanel/recent-apps")
}

// loadRecent reads the list from recentFile: one "unixtime<TAB>desktop-id" per line, newest first.
// A line without a time (hand-edited) counts as time 0. If the file doesn't exist yet, it adopts
// the list from the old xfconf property once and writes it out.
func (w *whisker) loadRecent() []string {
	w.recentLoaded = true
	b, err := os.ReadFile(recentFile())
	if err != nil {
		if w.cfg == nil {
			w.cfg = xfconfAll()
		}
		old := w.prop("recent")
		if len(old) > 0 && os.IsNotExist(err) {
			saveRecent(old)
		}
		return old
	}
	var ids []string
	times := map[string]int64{}
	for _, line := range strings.Split(string(b), "\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		id, ts := line, int64(0)
		if i := strings.IndexByte(line, '\t'); i >= 0 {
			ts, _ = strconv.ParseInt(strings.TrimSpace(line[:i]), 10, 64)
			id = strings.TrimSpace(line[i+1:])
		}
		ids = append(ids, id)
		times[id] = ts
	}
	recentMu.Lock()
	recentTimes = times
	recentMu.Unlock()
	return ids
}

var (
	recentMu    sync.Mutex
	recentTimes = map[string]int64{} // when each listed app was last used or installed
)

func saveRecent(ids []string) {
	recentMu.Lock()
	defer recentMu.Unlock()
	var sb strings.Builder
	for _, id := range ids {
		fmt.Fprintf(&sb, "%d\t%s\n", recentTimes[id], id)
	}
	path := recentFile()
	os.MkdirAll(filepath.Dir(path), 0o755)
	tmp := path + ".tmp"
	if os.WriteFile(tmp, []byte(sb.String()), 0o644) == nil {
		os.Rename(tmp, path)
	}
}

func (w *whisker) cmdFromCfg(key, def string) string {
	if v := w.prop(key); len(v) == 1 && v[0] != "" {
		return v[0]
	}
	return def
}

func (w *whisker) toggle(anchorX int) {
	if w.isOpen {
		w.close()
		return
	}
	w.open(anchorX)
}

// appsStamp is the newest mtime among the applications directories: installing or
// removing a .desktop file touches its directory, so a change means the menu is stale.
func appsStamp() time.Time {
	var newest time.Time
	dirs := []string{filepath.Join(os.Getenv("HOME"), ".local/share/applications")}
	for _, d := range strings.Split(os.Getenv("XDG_DATA_DIRS"), ":") {
		if d != "" {
			dirs = append(dirs, filepath.Join(d, "applications"))
		}
	}
	dirs = append(dirs, "/usr/share/applications", "/usr/local/share/applications")
	for _, d := range dirs {
		if st, err := os.Stat(d); err == nil && st.ModTime().After(newest) {
			newest = st.ModTime()
		}
	}
	return newest
}

func (w *whisker) open(anchorX int) {
	if stamp := appsStamp(); !w.loaded || stamp.After(w.appsLoaded) {
		w.appsLoaded = stamp
		w.loadData()
	}
	w.refreshConfig()
	w.noteInstalls()
	if w.bc != nil {
		weatherOpened(w.bc.out)
	}
	w.setQuery(nil)
	w.catScroll, w.hoverRow, w.hoverCat, w.hoverBtn, w.selRow = 0, -1, -1, -1, -1
	w.catIdx = catQuick
	if v := w.prop("default-category"); len(v) == 1 && v[0] == "2" {
		w.catIdx = catAll
	}
	w.hits, w.scoredApps, w.confirmID, w.userSel, w.ranMsg = nil, nil, "", false, ""
	w.valueHit, w.valueBuf = nil, nil
	if w.bc != nil {
		w.bc.Warm()
	}
	if w.avatar == nil {
		home, _ := os.UserHomeDir()
		face := filepath.Join(home, ".face")
		if _, err := os.Stat(face); err != nil {
			if v := w.prop("button-icon"); len(v) == 1 {
				face = v[0]
			}
		}
		w.avatar = loadPNG(face, 32)
		for i, n := range []string{"system-lock-screen-symbolic", "system-log-out-symbolic"} {
			w.btnIcons[i] = w.icon(n, 24)
		}
	}
	w.rebuildList()
	w.caretOn = true
	w.blinkTok++
	w.scheduleBlink()
	if w.keymap == nil {
		setup := xproto.Setup(w.c)
		w.minKC = setup.MinKeycode
		n := byte(setup.MaxKeycode-setup.MinKeycode) + 1
		w.loadKeymap(n)
	}

	w.x = min(max(monX+anchorX, monX), monX+monW-whW)
	w.y = monY + monH - panelH - whH
	wid, _ := xproto.NewWindowId(w.c)
	xproto.CreateWindow(w.c, w.scr.RootDepth, wid, w.scr.Root, int16(w.x), int16(w.y), whW, whH, 0,
		xproto.WindowClassInputOutput, w.scr.RootVisual,
		xproto.CwOverrideRedirect|xproto.CwEventMask, []uint32{1, xproto.EventMaskExposure | xproto.EventMaskKeyPress | xproto.EventMaskKeyRelease})
	xproto.MapWindow(w.c, wid)
	w.win, w.isOpen = wid, true
	whiskerOpen.Store(true)
	whiskerCenter.Store(fmt.Sprintf("%d %d", w.x+whW/2, w.y+whH/2))
	w.back, _ = xproto.NewPixmapId(w.c)
	xproto.CreatePixmap(w.c, w.scr.RootDepth, w.back, xproto.Drawable(wid), whW, whH)
	w.superArmed, w.superRel = !w.superHeld(), 0
	xproto.GrabPointer(w.c, false, wid, xproto.EventMaskButtonPress|xproto.EventMaskButtonRelease|xproto.EventMaskPointerMotion,
		xproto.GrabModeAsync, xproto.GrabModeAsync, xproto.WindowNone, xproto.CursorNone, xproto.TimeCurrentTime)
	w.grabKeyboard()
	w.paintAll()
}

func (w *whisker) grabKeyboard() {
	r, err := xproto.GrabKeyboard(w.c, false, w.win, xproto.TimeCurrentTime, xproto.GrabModeAsync, xproto.GrabModeAsync).Reply()
	w.kbGrabbed = err == nil && r.Status == xproto.GrabStatusSuccess
}

// whiskerOpen tells the control socket ("whisker?") whether the menu is up: Dictate then types into its search box.
var whiskerOpen atomic.Bool

// whiskerCenter is the middle of the open menu ("x y"), for the control socket's "whisker-pos": Dictate puts its popup on the same monitor.
var whiskerCenter atomic.Value

// loadKeymap reads the keyboard mapping of n keycodes; also after a MappingNotify, since xdotool
// remaps a spare keycode to type characters the layout lacks (umlauts).
func (w *whisker) loadKeymap(n byte) {
	if r, err := xproto.GetKeyboardMapping(w.c, w.minKC, n).Reply(); err == nil {
		w.keymap, w.kpc = r.Keysyms, int(r.KeysymsPerKeycode)
	}
}

func (w *whisker) close() {
	if !w.isOpen {
		return
	}
	xproto.UngrabPointer(w.c, xproto.TimeCurrentTime)
	xproto.UngrabKeyboard(w.c, xproto.TimeCurrentTime)
	xproto.DestroyWindow(w.c, w.win)
	xproto.FreePixmap(w.c, w.back)
	w.isOpen = false
	whiskerOpen.Store(false)
	w.ctx = nil
}

// ---- data for the app pane ----------------------------------------------------------

func (w *whisker) entriesByIDs(ids []string) []*appmenu.Entry {
	var out []*appmenu.Entry
	for _, id := range ids {
		if e := w.byID[id]; e != nil {
			out = append(out, e)
		}
	}
	return out
}

func (w *whisker) rebuildList() {
	w.hoverRow, w.selRow, w.userSel = -1, -1, false
	if len(w.query) > 0 {
		w.scoredApps = w.search(string(w.query))
		w.hits = nil
		w.confirmID, w.ranMsg = "", ""
		if w.bc != nil {
			w.bseq = w.bc.Ask(string(w.query))
		}
		w.setRows(w.searchRows())
		w.selRow = w.firstSelectable()
		return
	}
	w.hits, w.bseq = nil, 0
	var rows []wrow
	apps := func(es []*appmenu.Entry) {
		for _, e := range es {
			rows = append(rows, wrow{kind: rowApp, e: e})
		}
	}
	switch {
	case w.catIdx == catQuick:
		for _, id := range w.recentIDs {
			if cid, ok := strings.CutPrefix(id, "cmd:"); ok { // a command run through the menu
				for i := range w.allCmds {
					if w.allCmds[i].ID == cid {
						rows = append(rows, wrow{kind: rowCmd, hit: &w.allCmds[i]})
						break
					}
				}
			} else if e := w.byID[id]; e != nil {
				rows = append(rows, wrow{kind: rowApp, e: e})
			}
		}
		nRecent := len(rows)
		apps(w.entriesByIDs(w.favIDs))
		w.setPanes(rows, nRecent)
		return
	case w.catIdx == catCmds:
		for i := range w.allCmds {
			rows = append(rows, wrow{kind: rowCmd, hit: &w.allCmds[i]})
		}
		w.setRows(rows)
		w.panes[0].empty = tr("No commands available")
		return
	case w.catIdx == catAll:
		apps(w.all)
	default:
		apps(w.cats[w.catIdx-catFirstReal].Entries)
	}
	w.setRows(rows)
}

// setRows installs the rows as one pane, and the y offsets that scrolling and hit-testing use.
func (w *whisker) setRows(rows []wrow) {
	w.setPanes(rows, -1)
}

// setPanes installs the rows; split >= 0 cuts them into Recently Used (rows before split) and
// Favorites in two stacked panes of equal height.
func (w *whisker) setPanes(rows []wrow, split int) {
	w.rows = rows
	w.tops = make([]int, len(rows)+1)
	for i := range rows {
		w.tops[i+1] = w.tops[i] + rows[i].height()
	}
	h := w.listHeight()
	if split < 0 {
		w.panes = []pane{{h: h, to: len(rows)}}
		return
	}
	w.panes = []pane{
		{title: tr("Recently used or installed"), empty: tr("No recently used applications"), y: 0, h: h / 2, to: split},
		{title: tr("Favorites"), empty: tr("No favorites yet"), y: h / 2, h: h - h/2, from: split, to: len(rows)},
	}
}

func (w *whisker) firstSelectable() int {
	for i, r := range w.rows {
		if r.kind != rowFact {
			return i
		}
	}
	return -1
}

// searchRows merges the app matches with the matcher's commands: a command goes after the
// strong app matches (name equals/starts with the query) and before the weaker ones.
func (w *whisker) searchRows() []wrow {
	var cmds []wrow
	var facts []wrow
	var semApps []*appmenu.Entry // apps found by meaning rather than by name
	var bestApp float64
	for i := range w.hits {
		h := &w.hits[i]
		if h.Kind == "app" {
			e := w.byID[strings.TrimPrefix(h.ID, "app:")]
			if e != nil && h.Score >= whAppMin && len(semApps) < 3 && (len(semApps) == 0 || h.Score >= bestApp*0.85) {
				if len(semApps) == 0 {
					bestApp = h.Score
				}
				semApps = append(semApps, e)
			}
			continue
		}
		if h.Kind == "fact" && h.Action != "" && h.Score >= whCmdMin { // a fact with a suggested command: explanation + Enter
			if len(cmds) < 2 && (len(cmds) == 0 || h.Score >= cmds[0].hit.Score*0.9) {
				cmds = append(cmds, wrow{kind: rowHelp, hit: h, lines: wrapText(h.Sentence, 13, whListW-60, 4)})
			}
			continue
		}
		if h.Kind == "fact" { // answers to questions, best first; a sure command match makes them noise
			if h.Score >= whFactMin && len(facts) < 2 && (len(facts) == 0 || h.Score >= facts[0].hit.Score*0.9) {
				facts = append(facts, wrow{kind: rowFact, hit: h, lines: wrapText(h.Sentence, 13, whListW-60, 4)})
			}
			continue
		}
		// a second command only when it is nearly as good as the best one
		if h.Score >= whCmdMin && len(cmds) < 2 && (len(cmds) == 0 || h.Score >= cmds[0].hit.Score*0.9) {
			cmds = append(cmds, wrow{kind: rowCmd, hit: h})
		}
	}
	if len(cmds) > 0 && cmds[0].hit.Score >= 0.9 {
		facts = nil
	}
	cmds = append(cmds, facts...)
	var rows []wrow
	placed := false
	for _, a := range w.scoredApps {
		if !placed && a.s < 90 {
			rows, placed = append(rows, cmds...), true
		}
		rows = append(rows, wrow{kind: rowApp, e: a.e})
	}
	if !placed {
		rows = append(rows, cmds...)
	}
	for _, e := range semApps { // after the name matches, unless already listed
		dup := false
		for _, a := range w.scoredApps {
			dup = dup || a.e == e
		}
		if !dup {
			rows = append(rows, wrow{kind: rowApp, e: e})
		}
	}
	return rows
}

// onButler takes a matcher result for the current query; older ones are dropped.
func (w *whisker) onButler(r butlerResult) {
	if r.ran && r.ok {
		if r.app != "" {
			if e := w.byID[r.app]; e != nil {
				w.noteRecent(e.ID)
			}
		} else if r.id != "" {
			w.noteRecent("cmd:" + r.id)
		}
	}
	if r.weather { // a new weather reading for the header
		if w.isOpen {
			w.put(w.paintHeader(), 0, 0)
		}
		return
	}
	if r.status { // the matcher began indexing or finished loading: update the status line
		if w.isOpen && len(w.query) > 0 {
			w.put(w.paintList(), whListX, whListTop)
		}
		return
	}
	if r.cmdList != nil {
		w.allCmds = r.cmdList
		if w.isOpen && len(w.query) == 0 && w.catIdx == catCmds {
			w.rebuildList()
			w.paintAll()
		}
		return
	}
	if !w.isOpen {
		return
	}
	switch {
	case r.ran:
		w.ranID, w.ranMsg, w.ranOK, w.ranAt = r.id, r.reply, r.ok, time.Now()
		w.put(w.paintList(), whListX, whListTop)
		out := w.bc.out
		time.AfterFunc(1500*time.Millisecond, func() {
			select {
			case out <- butlerResult{clear: true}:
			default:
			}
		})
		return
	case r.clear:
		if w.ranMsg != "" && time.Since(w.ranAt) >= 1400*time.Millisecond {
			w.ranMsg = ""
			w.put(w.paintList(), whListX, whListTop)
		}
		return
	}
	if w.valueHit != nil || r.seq != w.bseq || len(w.query) == 0 {
		return
	}
	w.hits = r.hits
	var keep string
	if w.userSel && w.selRow >= 0 && w.selRow < len(w.rows) {
		keep = w.rows[w.selRow].key()
	}
	w.setRows(w.searchRows())
	w.selRow = w.firstSelectable()
	for i, rw := range w.rows {
		if keep != "" && rw.key() == keep {
			w.selRow = i
		}
	}
	w.put(w.paintList(), whListX, whListTop)
}

// search ranks name matches above generic name, keywords, comment and command matches.
// searchNorm lowercases and turns punctuation into spaces, so a dictated "Push it." finds "Push it"
// and "push-it" alike.
func searchNorm(s string) string {
	return strings.Join(strings.FieldsFunc(strings.ToLower(s), func(r rune) bool {
		return !unicode.IsLetter(r) && !unicode.IsDigit(r)
	}), " ")
}

func (w *whisker) search(q string) []scoredEntry {
	q = searchNorm(q)
	var hits []scoredEntry
	for _, e := range w.all {
		name := searchNorm(e.Name)
		s := 0
		switch {
		case name == q:
			s = 100
		case strings.HasPrefix(name, q):
			s = 90
		case strings.Contains(name, " "+q):
			s = 80
		case strings.Contains(name, q):
			s = 70
		case strings.Contains(searchNorm(e.GenericName), q):
			s = 50
		default:
			for _, k := range e.Keywords {
				if strings.Contains(searchNorm(k), q) {
					s = 40
					break
				}
			}
			if s == 0 && strings.Contains(searchNorm(e.Comment), q) {
				s = 30
			}
			if s == 0 && strings.Contains(searchNorm(e.Exec), q) {
				s = 20
			}
		}
		if s > 0 {
			hits = append(hits, scoredEntry{e, s})
		}
	}
	// by score; within a score the recently used apps come first (most recent first), the rest
	// keep their name order (entries are already name-sorted)
	recent := map[string]int{}
	for i, id := range w.recentIDs {
		recent[id] = i
	}
	rank := func(e *appmenu.Entry) int {
		if r, ok := recent[e.ID]; ok {
			return r
		}
		return len(recent) + 1
	}
	var out []scoredEntry
	for s := 100; s > 0; s-- {
		var group []scoredEntry
		for _, h := range hits {
			if h.s == s {
				group = append(group, h)
			}
		}
		sort.SliceStable(group, func(i, j int) bool { return rank(group[i].e) < rank(group[j].e) })
		out = append(out, group...)
	}
	return firefoxDefaultFirst(out)
}

// firefoxDefaultFirst: the two Firefox entries ("protected" / "unprotected", see
// lib/jail-apply.sh) sort alphabetically, which is unrelated to which one is the user's default.
// browser-sandbox.desktop is always the default one (its name follows the jail mode), so when both
// are near the top and the other one comes first, swap them. Only at equal score, so the list
// stays ordered by score.
func firefoxDefaultFirst(out []scoredEntry) []scoredEntry {
	const top = 8
	def, other := -1, -1
	for i, h := range out {
		if i >= top {
			break
		}
		switch h.e.ID {
		case "browser-sandbox.desktop":
			def = i
		case "browser-unsandboxed.desktop":
			other = i
		}
	}
	if def >= 0 && other >= 0 && other < def && out[def].s == out[other].s {
		out[def], out[other] = out[other], out[def]
	}
	return out
}

func (w *whisker) catCount() int { return catFirstReal + len(w.cats) }

func (w *whisker) catName(i int) string {
	switch i {
	case catQuick:
		return tr("Quickstart")
	case catCmds:
		return tr("Commands")
	case catAll:
		return tr("All Applications")
	}
	return w.cats[i-catFirstReal].Name
}

func (w *whisker) catIcon(i int) string {
	switch i {
	case catQuick:
		return "emblem-favorite"
	case catCmds:
		return "system-run"
	case catAll:
		return "applications-other"
	}
	return w.cats[i-catFirstReal].Icon
}

// ---- rendering -----------------------------------------------------------------------

func rect(img *image.RGBA, r image.Rectangle, c color.RGBA) {
	draw.Draw(img, r, image.NewUniform(c), image.Point{}, draw.Src)
}

func frame(img *image.RGBA, r image.Rectangle, c color.RGBA) {
	rect(img, image.Rect(r.Min.X, r.Min.Y, r.Max.X, r.Min.Y+1), c)
	rect(img, image.Rect(r.Min.X, r.Max.Y-1, r.Max.X, r.Max.Y), c)
	rect(img, image.Rect(r.Min.X, r.Min.Y, r.Min.X+1, r.Max.Y), c)
	rect(img, image.Rect(r.Max.X-1, r.Min.Y, r.Max.X, r.Max.Y), c)
}

func blit(img *image.RGBA, src *image.RGBA, x, y int) {
	if src == nil {
		return
	}
	b := src.Bounds()
	draw.Draw(img, image.Rect(x, y, x+b.Dx(), y+b.Dy()), src, b.Min, draw.Over)
}

func textAt(img *image.RGBA, x, y int, text string, c color.RGBA, bold bool, px float64, maxW int) {
	t := []rune(text)
	for len(t) > 0 {
		s := string(t)
		if len(t) < len([]rune(text)) {
			s += "…"
		}
		sp := []gfx.Span{{Text: s, Scale: 1, Bold: bold, Color: c}}
		if maxW <= 0 || gfx.Measure(sp, px).W <= maxW {
			gfx.Draw(img, x, y, sp, px)
			return
		}
		t = t[:len(t)-1]
	}
}

func (w *whisker) paintHeader() *image.RGBA {
	img := image.NewRGBA(image.Rect(0, 0, whW, whHeaderH))
	rect(img, img.Bounds(), whBg)
	blit(img, w.avatar, 10, 10)
	textAt(img, 52, 14, w.headerName(), whInk, true, 17, 300)
	if wt := weatherText(); wt != "" {
		textAt(img, whWxX, 17, wt, whDim, false, 15, 160)
	}
	for i, ic := range w.btnIcons {
		x := whW - 8 - (2-i)*44 + 8
		if i == w.hoverBtn {
			rect(img, image.Rect(x-4, 8, x+36, 44), whHover)
		}
		blit(img, ic, x+4, 14)
	}
	return img
}

// headerName is the user name, except for the default account: "Cyberbeest Session h:mm", the time since boot.
func (w *whisker) headerName() string {
	if w.userName != "cyberbeest" {
		return w.userName
	}
	data, err := os.ReadFile("/proc/uptime")
	f := strings.Fields(string(data))
	if err != nil || len(f) == 0 {
		return w.userName
	}
	secs, _ := strconv.ParseFloat(f[0], 64)
	return fmt.Sprintf("%s %d:%02d", tr("Cyberbeest Session"), int(secs)/3600, int(secs)%3600/60)
}

func btnRect(i int) image.Rectangle {
	x := whW - 8 - (2-i)*44 + 8
	return image.Rect(x-4, 8, x+36, 44)
}

func (w *whisker) paintSearch() *image.RGBA {
	img := image.NewRGBA(image.Rect(0, 0, whW, whSearchH+4))
	rect(img, img.Bounds(), whBg)
	r := image.Rect(8, 0, whW-8, whSearchH)
	rect(img, r, color.RGBA{255, 255, 255, 255})
	frame(img, r, whFocus)
	frame(img, r.Inset(1), whFocus)
	textAt(img, 18, 7, "\U0001F50D︎", whDim, false, 14, 0)
	text := string(w.query)
	caret, anc := w.qpos, w.qanc
	if w.valueHit != nil {
		text = w.valueSentence()
		caret, anc = len([]rune(text)), len([]rune(text))
	}
	rs := []rune(text)
	caret, anc = min(caret, len(rs)), min(anc, len(rs))
	at := func(i int) int { return 40 + min(textWidth(string(rs[:i]), 13), whW-80) }
	if caret != anc {
		rect(img, image.Rect(at(min(caret, anc)), 5, at(max(caret, anc)), 27), color.RGBA{0xb3, 0xd4, 0xfc, 255})
	}
	if text == "" {
		textAt(img, 40, 8, tr("App name, command or question"), whDim, false, 13, whW-80) // placeholder
	} else {
		textAt(img, 40, 8, text, whInk, false, 13, whW-80)
	}
	if w.caretOn {
		rect(img, image.Rect(at(caret)+1, 7, at(caret)+2, 25), whInk)
	}
	return img
}

// gradH fills r with a left-to-right gradient from c0 to c1.
func gradH(img *image.RGBA, r image.Rectangle, c0, c1 color.RGBA) {
	n := max(r.Dx()-1, 1)
	for x := r.Min.X; x < r.Max.X; x++ {
		t := x - r.Min.X
		l := func(a, b uint8) uint8 { return uint8(int(a) + (int(b)-int(a))*t/n) }
		rect(img, image.Rect(x, r.Min.Y, x+1, r.Max.Y), color.RGBA{l(c0.R, c1.R), l(c0.G, c1.G), l(c0.B, c1.B), 255})
	}
}

func (w *whisker) listHeight() int { return whListBottom - whListTop }

func (w *whisker) paintList() *image.RGBA {
	img := image.NewRGBA(image.Rect(0, 0, whListW, w.listHeight()))
	rect(img, img.Bounds(), whListBg)
	for pi := range w.panes {
		p := &w.panes[pi]
		if p.title != "" {
			gradH(img, image.Rect(0, p.y, whListW, p.cy()), whBg, color.RGBA{0xe2, 0xdf, 0xdb, 255})
			if pi > 0 {
				rect(img, image.Rect(0, p.y, whListW, p.y+1), whBorder)
			}
			textAt(img, 12, p.y+5, p.title, whInk, true, 12, whListW-24)
		}
		draw.Draw(img, image.Rect(0, p.cy(), whListW, p.cy()+p.ch()), w.paintPane(p), image.Point{}, draw.Src)
	}
	if st := w.butlerStatus(); st != "" { // Butler is not ready: say why a search takes long
		h := img.Bounds().Dy()
		rect(img, image.Rect(1, h-22, whListW-1, h-1), whBg)
		rect(img, image.Rect(1, h-23, whListW-1, h-22), whSepLine)
		textAt(img, 12, h-19, st, whDim, false, 12, whListW-24)
	}
	frame(img, img.Bounds(), whBorder)
	return img
}

// butlerStatus is the text for the status line at the bottom of the list while Butler loads or indexes.
func (w *whisker) butlerStatus() string {
	if w.bc == nil || len(w.query) == 0 {
		return ""
	}
	switch w.bc.State() {
	case "indexing":
		return tr("Butler is updating its knowledge…")
	case "starting":
		return tr("Butler is starting…")
	}
	return ""
}

// paintPane draws the visible rows of one pane, with its scrollbar.
// wrapText breaks text into at most maxLines lines of width maxW; the last line keeps the rest
// of the text and textAt cuts it with … when it does not fit.
func wrapText(text string, px float64, maxW, maxLines int) []string {
	var lines []string
	cur := ""
	for _, word := range strings.Fields(text) {
		try := strings.TrimSpace(cur + " " + word)
		if cur != "" && textWidth(try, px) > maxW {
			if len(lines) == maxLines-1 {
				return append(lines, try)
			}
			lines, cur = append(lines, cur), word
			continue
		}
		cur = try
	}
	if cur != "" {
		lines = append(lines, cur)
	}
	return lines
}

func (w *whisker) paintPane(p *pane) *image.RGBA {
	h := p.ch()
	img := image.NewRGBA(image.Rect(0, 0, whListW, h))
	rect(img, img.Bounds(), whListBg)
	base := w.tops[p.from]
	for i := p.from; i < p.to && w.tops[i]-base-p.scroll < h; i++ {
		y := w.tops[i] - base - p.scroll
		r := w.rows[i]
		rh := r.height()
		if y+rh <= 0 {
			continue
		}
		if r.kind == rowFact {
			blit(img, w.icon("dialog-information", whAppIcon), 6, y+6)
			textAt(img, 46, y+4, tr("Answer")+"  ·  "+r.hit.Category, whDim, false, 12, whListW-56)
			for li, l := range r.lines {
				textAt(img, 46, y+22+17*li, l, whInk, false, 13, whListW-56)
			}
			rect(img, image.Rect(0, y+rh-1, whListW, y+rh), whSepLine)
			continue
		}
		switch {
		case i == w.selRow:
			rect(img, image.Rect(0, y, whListW, y+rh), whSel)
		case i == w.hoverRow:
			rect(img, image.Rect(0, y, whListW, y+rh), whHover)
		}
		if r.kind == rowHelp {
			rect(img, image.Rect(0, y, 3, y+rh), whFocus)
			blit(img, w.icon("help-browser", whAppIcon), 6, y+6)
			textAt(img, 46, y+4, r.hit.Category, whDim, false, 12, whListW-56)
			for li, l := range r.lines {
				textAt(img, 46, y+22+17*li, l, whInk, false, 13, whListW-56)
			}
			act := "↵  " + r.hit.Action
			switch {
			case w.confirmID == r.hit.ID:
				act = tr("Press Enter again to confirm")
			case w.ranID == r.hit.ID && w.ranMsg != "":
				act = "✓  " + w.ranMsg
				if !w.ranOK {
					act = "✗  " + w.ranMsg
				}
			}
			textAt(img, 46, y+22+17*len(r.lines), act, whFocus, true, 13, whListW-56)
			continue
		}
		if r.kind == rowCmd {
			rect(img, image.Rect(0, y, 3, y+whAppRowH), whFocus) // accent bar: this row is a command
			blit(img, w.icon("system-run", whAppIcon), 6, y+(whAppRowH-whAppIcon)/2)
			title := r.hit.Sentence
			if w.valueHit != nil && w.valueHit.ID == r.hit.ID {
				title = w.valueSentence()
			}
			textAt(img, 46, y+3, title, whInk, true, 13, whListW-56)
			sub := tr("Command") + "  ·  " + r.hit.Category
			switch {
			case w.valueHit != nil && w.valueHit.ID == r.hit.ID:
				sub = tr("Type a number, Enter runs it, Esc goes back")
			case r.hit.NeedsValue:
				sub = tr("Add a value, for example 50")
			case w.confirmID == r.hit.ID:
				sub = tr("Press Enter again to confirm")
			case w.ranID == r.hit.ID && w.ranMsg != "":
				sub = "✓  " + w.ranMsg
				if !w.ranOK {
					sub = "✗  " + w.ranMsg
				}
			}
			textAt(img, 46, y+20, sub, whDim, false, 13, whListW-56)
			continue
		}
		e := r.e
		blit(img, w.icon(e.Icon, whAppIcon), 6, y+(whAppRowH-whAppIcon)/2)
		textAt(img, 46, y+3, e.Name, whInk, true, 13, whListW-56)
		sub := e.Comment
		if sub == "" {
			sub = e.GenericName
		}
		textAt(img, 46, y+20, sub, whInk, false, 13, whListW-56)
	}
	if p.to == p.from {
		msg := p.empty
		if msg == "" {
			msg = "No applications"
		}
		textAt(img, 12, 12, msg, whDim, false, 13, 0)
	}
	w.scrollbar(img, w.tops[p.to]-base, p.scroll)
	return img
}

func (w *whisker) scrollbar(img *image.RGBA, total, scroll int) {
	h := img.Bounds().Dy()
	if total <= h {
		return
	}
	bh := max(h*h/total, 24)
	by := (h - bh) * scroll / (total - h)
	rect(img, image.Rect(img.Bounds().Dx()-9, by+2, img.Bounds().Dx()-3, by+bh-2), color.RGBA{0xb0, 0xae, 0xaa, 255})
}

func (w *whisker) catRowY(i int) int { // y within the category pane
	y := i*whCatRowH + 2
	if i >= catFirstReal {
		y += 8 // separator gap
	}
	return y - w.catScroll
}

func (w *whisker) paintCats() *image.RGBA {
	h := w.listHeight()
	img := image.NewRGBA(image.Rect(0, 0, whCatW, h))
	rect(img, img.Bounds(), whBg)
	for i := 0; i < w.catCount(); i++ {
		y := w.catRowY(i)
		if y+whCatRowH < 0 || y > h {
			continue
		}
		if i == catFirstReal {
			rect(img, image.Rect(4, y-5, whCatW-12, y-4), whSepLine)
		}
		sel := len(w.query) == 0 && i == w.catIdx
		switch {
		case sel:
			rect(img, image.Rect(0, y, whCatW-8, y+whCatRowH), whSel)
		case i == w.hoverCat:
			rect(img, image.Rect(0, y, whCatW-8, y+whCatRowH), whHover)
		}
		blit(img, w.icon(w.catIcon(i), whCatIcon), 8, y+(whCatRowH-whCatIcon)/2)
		textAt(img, 40, y+(whCatRowH-16)/2, w.catName(i), whInk, false, 13, whCatW-56)
	}
	total := w.catRowY(w.catCount()-1) + w.catScroll + whCatRowH + 8
	w.scrollbar(img, total, w.catScroll)
	return img
}

// put paints img into the back pixmap and copies just that area to the window.
func (w *whisker) put(img *image.RGBA, x, y int) {
	w.putBack(img, x, y)
	b := img.Bounds()
	w.flush(x, y, b.Dx(), b.Dy())
}

func (w *whisker) flush(x, y, wd, ht int) {
	xproto.CopyArea(w.c, xproto.Drawable(w.back), xproto.Drawable(w.win), w.gc, int16(x), int16(y), int16(x), int16(y), uint16(wd), uint16(ht))
}

func (w *whisker) putBack(img *image.RGBA, x, y int) {
	b := img.Bounds()
	buf := make([]byte, b.Dx()*b.Dy()*4)
	for i := 0; i < b.Dx()*b.Dy(); i++ {
		p := img.Pix[i*4:]
		buf[i*4], buf[i*4+1], buf[i*4+2] = p[2], p[1], p[0]
	}
	putBGRX(w.c, xproto.Drawable(w.back), w.gc, w.scr.RootDepth, x, y, b.Dx(), b.Dy(), buf)
}

func (w *whisker) paintAll() {
	bg := image.NewRGBA(image.Rect(0, 0, whW, whH))
	rect(bg, bg.Bounds(), whBg)
	frame(bg, bg.Bounds(), whBorder)
	w.putBack(bg, 0, 0)
	w.putBack(w.paintHeader(), 0, 0)
	w.putBack(w.paintSearch(), 0, whSearchY)
	w.putBack(w.paintList(), whListX, whListTop)
	w.putBack(w.paintCats(), whCatX, whListTop)
	w.flush(0, 0, whW, whH) // one copy, so the user never sees a half-painted frame
	go FlushIconCache()
}

// ---- input ---------------------------------------------------------------------------

func (w *whisker) launch(e *appmenu.Entry) {
	l := &launcher{exec: e.Exec, dir: e.Path, term: e.Terminal, name: e.Name}
	run(l.command())
	noticeStart(l.name)
	w.noteRecent(e.ID)
	w.close()
}

// valueSentence is the asking command's sentence with the typed digits in place of the dots.
func (w *whisker) valueSentence() string {
	v := string(w.valueBuf)
	if v == "" {
		v = "…"
	}
	return strings.Replace(w.valueHit.Sentence, "…", v, 1)
}

// valueKey handles typing while a command asks for its number: digits, BackSpace, Enter, Esc.
func (w *whisker) valueKey(ks xproto.Keysym) {
	digit := -1
	switch {
	case ks >= '0' && ks <= '9':
		digit = int(ks - '0')
	case ks >= 0xffb0 && ks <= 0xffb9: // keypad
		digit = int(ks - 0xffb0)
	}
	switch {
	case ks == 0xff1b: // Escape: back to the search text
		w.valueHit, w.valueBuf = nil, nil
	case ks == 0xff08: // BackSpace: leave when nothing is left to delete
		if len(w.valueBuf) == 0 {
			w.valueHit = nil
		} else {
			w.valueBuf = w.valueBuf[:len(w.valueBuf)-1]
		}
	case ks == 0xff0d || ks == 0xff8d: // Return
		if len(w.valueBuf) == 0 {
			return
		}
		// the server reads the number from the sentence, like any typed command
		id := w.valueHit.ID
		text := w.valueSentence()
		if len(w.query) > 0 {
			text = strings.TrimSpace(string(w.query)) + " " + string(w.valueBuf) + "%"
		}
		w.valueHit, w.valueBuf = nil, nil
		if len(w.query) > 0 { // the search box now shows the full sentence: Enter repeats it, editing changes it
			w.setQuery([]rune(text))
			w.rebuildList()
		}
		w.ranID = id
		if w.bc != nil {
			w.bc.Run(id, text)
		}
	case digit >= 0 && len(w.valueBuf) < 3:
		w.valueBuf = append(w.valueBuf, rune('0'+digit))
	}
	w.paintAll()
}

// runCommand runs a matcher command. Commands that need a value or a second Enter stay open.
func (w *whisker) runCommand(h *butlerHit) {
	if h.NeedsValue {
		hit := *h
		w.valueHit, w.valueBuf = &hit, nil
		w.paintAll()
		return
	}
	if h.Confirm && w.confirmID != h.ID {
		w.confirmID = h.ID
		w.put(w.paintList(), whListX, whListTop)
		return
	}
	// the menu stays open: run it again, or edit the sentence
	w.confirmID, w.ranMsg = "", ""
	w.ranID = h.ID
	if w.bc != nil {
		w.bc.Run(h.ID, string(w.query))
	}
}

// activate runs the row: launches the app or runs the command.
func (w *whisker) activate(i int) {
	if i < 0 || i >= len(w.rows) {
		return
	}
	switch r := w.rows[i]; r.kind {
	case rowApp:
		w.launch(r.e)
	case rowCmd, rowHelp:
		w.runCommand(r.hit)
	}
}

// moveSel moves the keyboard selection by d rows, skipping section headers.
func (w *whisker) moveSel(d int) {
	if len(w.rows) == 0 {
		return
	}
	step := 1
	if d < 0 {
		step = -1
	}
	i := w.selRow
	if i < 0 {
		i = -1
		if d < 0 {
			i = len(w.rows)
		}
	}
	for n := 0; n < absInt(d); n++ {
		j := i + step
		for j >= 0 && j < len(w.rows) && w.rows[j].kind == rowFact { // answers are read, not picked
			j += step
		}
		if j < 0 || j >= len(w.rows) {
			break
		}
		i = j
	}
	if i < 0 || i >= len(w.rows) {
		i = w.firstSelectable()
	}
	w.selRow, w.userSel = i, true
	if i >= 0 {
		w.ensureVisible(i)
	}
	w.put(w.paintList(), whListX, whListTop)
}

func absInt(n int) int {
	if n < 0 {
		return -n
	}
	return n
}

// noteLauncherStart lists an app started from a panel launcher under Recently Used: the launcher's
// file name is usually the desktop id, otherwise the app with the same command line is taken.
func (w *whisker) noteLauncherStart(path, exec, name string) {
	if e := w.byID[filepath.Base(path)]; e != nil {
		w.noteRecent(e.ID)
		return
	}
	want := execKey(exec)
	for _, e := range w.all {
		if e.Exec == exec || (want != "" && execKey(e.Exec) == want) {
			w.noteRecent(e.ID)
			return
		}
	}
	for _, e := range w.all {
		if name != "" && e.Name == name {
			w.noteRecent(e.ID)
			return
		}
	}
}

// execKey reduces an Exec line to its command and arguments without field codes (%U, %f...)
// and without the directory of the command, so "/opt/x/app %U" and "app" compare equal.
func execKey(exec string) string {
	var f []string
	for _, t := range strings.Fields(exec) {
		if len(t) == 2 && t[0] == '%' {
			continue
		}
		f = append(f, t)
	}
	if len(f) == 0 {
		return ""
	}
	f[0] = filepath.Base(f[0])
	return strings.Join(f, " ")
}

// knownAppsFile lists the desktop ids the menu has already seen; one that shows up later was installed since.
func knownAppsFile() string {
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".config/cyberbeest/whisker-known-apps")
}

// noteInstalls lists apps installed since the last look under Recently Used. The first run only
// records what is there, so a machine doesn't start with every app marked as new.
func (w *whisker) noteInstalls() {
	path := knownAppsFile()
	known := map[string]bool{}
	b, err := os.ReadFile(path)
	first := err != nil
	for _, id := range strings.Split(string(b), "\n") {
		if id != "" {
			known[id] = true
		}
	}
	var fresh []string
	for _, e := range w.all {
		if !known[e.ID] {
			known[e.ID] = true
			fresh = append(fresh, e.ID)
		}
	}
	if len(fresh) == 0 {
		return
	}
	if !first {
		sort.Strings(fresh)
		for _, id := range fresh {
			w.noteInstalled(id)
		}
	}
	ids := make([]string, 0, len(known))
	for id := range known {
		ids = append(ids, id)
	}
	sort.Strings(ids)
	os.MkdirAll(filepath.Dir(path), 0o755)
	os.WriteFile(path, []byte(strings.Join(ids, "\n")+"\n"), 0o644)
}

// recentMax is the length of the Recently Used list; the old Xfce Whisker recent-items-max
// setting (10) is deliberately ignored.
func (w *whisker) recentMax() int { return 50 }

// noteInstalled puts a freshly installed app at the top, stamped with the time it was noticed,
// so it is easy to find and start.
func (w *whisker) noteInstalled(id string) { w.noteRecent(id) }

func (w *whisker) noteRecent(id string) {
	if !w.recentLoaded { // a launch before the menu was first opened must not replace the saved list
		w.recentIDs = w.loadRecent()
	}
	max := w.recentMax()
	ids := []string{id}
	for _, r := range w.recentIDs {
		if r != id && len(ids) < max {
			ids = append(ids, r)
		}
	}
	w.recentIDs = ids
	recentMu.Lock()
	recentTimes[id] = time.Now().Unix()
	recentMu.Unlock()
	saveRecent(ids)
}

// setXfconfArray stores a string array property in xfce4-panel's channel.
func setXfconfArray(prop string, vals []string) {
	args := []string{"-c", "xfce4-panel", "-p", prop, "-n", "-a"}
	for _, v := range vals {
		args = append(args, "-t", "string", "-s", v)
	}
	exec.Command("xfconf-query", args...).Run()
}

// paneAtY is the pane under window y, or -1.
func (w *whisker) paneAtY(py int) int {
	rel := py - whListTop
	for i, p := range w.panes {
		if rel >= p.y && rel < p.y+p.h {
			return i
		}
	}
	return -1
}

// listRowAt is the row under window y, or -1 (pane titles are not rows).
func (w *whisker) listRowAt(py int) int {
	pi := w.paneAtY(py)
	if pi < 0 {
		return -1
	}
	p := w.panes[pi]
	rel := py - whListTop
	if rel < p.cy() {
		return -1
	}
	off := rel - p.cy() + p.scroll
	for i := p.from; i < p.to; i++ {
		if off < w.tops[i+1]-w.tops[p.from] {
			if w.rows[i].kind == rowFact {
				return -1
			}
			return i
		}
	}
	return -1
}

func (w *whisker) catAtY(py int) int {
	for i := 0; i < w.catCount(); i++ {
		y := w.catRowY(i) + whListTop
		if py >= y && py < y+whCatRowH {
			return i
		}
	}
	return -1
}

// scrollbarPane is the pane whose scrollbar strip is under window (px, py), or -1.
func (w *whisker) scrollbarPane(px, py int) int {
	if px < whListX+whListW-16 || px >= whListX+whListW {
		return -1
	}
	pi := w.paneAtY(py)
	if pi < 0 || py-whListTop < w.panes[pi].cy() || w.tops[w.panes[pi].to]-w.tops[w.panes[pi].from] <= w.panes[pi].ch() {
		return -1
	}
	return pi
}

// thumb is the scrollbar thumb of pane pi: its height and top (the same maths as scrollbar()).
func (w *whisker) thumb(pi int) (bh, top int) {
	p := w.panes[pi]
	h, total := p.ch(), w.tops[p.to]-w.tops[p.from]
	bh = max(h*h/total, 24)
	return bh, (h - bh) * p.scroll / (total - h)
}

// dragStart grabs the thumb where it was hit, or centres it on the pointer when the click was beside it.
func (w *whisker) dragStart(pi, py int) {
	bh, top := w.thumb(pi)
	rel := py - whListTop - w.panes[pi].cy()
	w.dragging, w.dragPane, w.dragOff = true, pi, bh/2
	if rel >= top && rel < top+bh {
		w.dragOff = rel - top
		return
	}
	w.dragScroll(pi, py)
}

const whCaretBlink = 530 * time.Millisecond

func (w *whisker) scheduleBlink() {
	tok := w.blinkTok
	time.AfterFunc(whCaretBlink, func() { ctlCmds <- "whisker-blink:" + strconv.Itoa(tok) })
}

// blinkTick flips the caret; typing shows it again at once (key() paints with caretOn set).
func (w *whisker) blinkTick(tok int) {
	if !w.isOpen || tok != w.blinkTok {
		return
	}
	if !w.kbGrabbed {
		w.grabKeyboard() // opened while Super was held (dictation by holding the key): try again
	}
	w.caretOn = !w.caretOn
	w.put(w.paintSearch(), 0, whSearchY)
	w.scheduleBlink()
}

// catTick opens the hovered category when the pointer has rested on it since the timer started.
func (w *whisker) catTick(tok int) {
	if !w.isOpen || tok != w.catToken || w.hoverCat < 0 || len(w.query) > 0 || w.hoverCat == w.catIdx {
		return
	}
	w.catIdx = w.hoverCat
	w.rebuildList()
	w.put(w.paintList(), whListX, whListTop)
	w.put(w.paintCats(), whCatX, whListTop)
}

// dragTick repaints for the latest pointer position at most every 16 ms. Painting the list takes
// longer than the pointer needs to send motion events, and handling every one lags behind the mouse.
func (w *whisker) dragTick() {
	if !w.dragging || !w.isOpen {
		w.dragTimer = false
		return
	}
	if wait := 16*time.Millisecond - time.Since(w.dragAt); wait > 0 {
		if !w.dragTimer {
			w.dragTimer = true
			time.AfterFunc(wait, func() { ctlCmds <- "whisker-drag" })
		}
		return
	}
	w.dragTimer = false
	w.dragAt = time.Now()
	w.dragScroll(w.dragPane, w.dragY)
}

// dragScroll moves the thumb of pane pi so it follows window y.
func (w *whisker) dragScroll(pi, py int) {
	p := &w.panes[pi]
	h, total := p.ch(), w.tops[p.to]-w.tops[p.from]
	bh, _ := w.thumb(pi)
	rel := py - whListTop - p.cy() - w.dragOff
	p.scroll = 0
	w.scrollPane(pi, (total-h)*min(max(rel, 0), h-bh)/(h-bh))
	w.put(w.paintList(), whListX, whListTop)
}

func (w *whisker) scrollPane(pi, delta int) {
	if pi < 0 {
		return
	}
	p := &w.panes[pi]
	maxScroll := max(w.tops[p.to]-w.tops[p.from]-p.ch(), 0)
	p.scroll = min(max(p.scroll+delta, 0), maxScroll)
}

func (w *whisker) scrollCats(delta int) {
	total := w.catCount()*whCatRowH + 12
	w.catScroll = min(max(w.catScroll+delta, 0), max(total-w.listHeight(), 0))
}

func (w *whisker) ensureVisible(row int) {
	for pi := range w.panes {
		p := &w.panes[pi]
		if row < p.from || row >= p.to {
			continue
		}
		top, bot := w.tops[row]-w.tops[p.from], w.tops[row+1]-w.tops[p.from]
		if top < p.scroll {
			p.scroll = top
		} else if bot > p.scroll+p.ch() {
			p.scroll = bot - p.ch()
		}
		return
	}
}

func (w *whisker) runButton(i int) {
	cmd := ""
	switch i {
	case 0:
		cmd = w.cmdFromCfg("command-lockscreen", "xflock4")
	case 1:
		cmd = w.cmdFromCfg("command-logout", "xfce4-session-logout")
	}
	w.close()
	if cmd != "" {
		run(shell(cmd))
	}
}

// keysymFor translates a key press using the server's keyboard mapping.
func (w *whisker) keysymFor(code xproto.Keycode, state uint16) xproto.Keysym {
	if w.kpc == 0 {
		return 0
	}
	base := int(code-w.minKC) * w.kpc
	col := 0
	if state&0x80 != 0 && w.kpc > 4 { // Mod5: ISO_Level3_Shift (AltGr)
		col = 4
	}
	if state&1 != 0 {
		col++
	}
	if base+col >= len(w.keymap) || w.keymap[base+col] == 0 {
		col &^= 1
	}
	ks := w.keymap[base+col]
	if state&2 != 0 && state&1 == 0 && col == 0 && ks >= 'a' && ks <= 'z' { // CapsLock
		ks -= 32
	}
	return ks
}

func (w *whisker) key(code xproto.Keycode, state uint16) {
	w.caretOn = true
	ks := w.keysymFor(code, state)
	if state&8 != 0 && (ks == 0xff09 || ks == 0xfe20 || ks == 0xffc1) { // Alt+Tab, Alt+Shift+Tab, Alt+F4: people use these to get out
		w.close()
		return
	}
	if ks == 0xff61 { // Print: the keyboard grab hides it from the global shortcut; shoot the whole screen with the menu still open, into Pictures and the clipboard (no dialog, which the grabs would block)
		dir, _ := exec.Command("xdg-user-dir", "PICTURES").Output()
		// an explicit file name: with a bare directory xfce4-screenshooter fell back to its dialog.
		// The clipboard copy is xclip's: the screenshooter's own -c took ~10 s.
		file := filepath.Join(strings.TrimSpace(string(dir)), time.Now().Format("Screenshot_2006-01-02_15-04-05.jpg"))
		// Shot as PNG (lossless, and what pastes into Claude), saved as JPEG, clipboard gets the PNG.
		cmd := exec.Command("sh", "-c", `png=$(mktemp --suffix=.png) && xfce4-screenshooter -f -s "$png" && convert "$png" -quality 92 "$1" && notify-send -i camera-photo Screenshot "Saved: $1 (PNG copied)" && xclip -selection clipboard -t image/png -i "$png"; sleep 2; rm -f "$png"`, "sh", file)
		cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
		if cmd.Start() == nil {
			go cmd.Wait()
		}
		return
	}
	if w.valueHit != nil {
		w.valueKey(ks)
		return
	}
	if w.ctx != nil {
		w.closeCtx()
		if ks == 0xff1b {
			return
		}
	}
	ctrl, shift := state&4 != 0, state&1 != 0
	if ctrl {
		w.ctrlKey(ks)
		return
	}
	lo, hi := w.selRange()
	switch ks {
	case 0xff51, 0xff53: // Left, Right
		to := w.qpos - 1
		if ks == 0xff53 {
			to = w.qpos + 1
		}
		if lo != hi && !shift { // collapse to the edge of the selection
			to = lo
			if ks == 0xff53 {
				to = hi
			}
		}
		w.moveCaret(to, shift)
		return
	case 0xff50, 0xff57: // Home, End
		w.moveCaret(map[xproto.Keysym]int{0xff50: 0, 0xff57: len(w.query)}[ks], shift)
		return
	case 0xffff: // Delete
		if lo == hi {
			hi = min(hi+1, len(w.query))
		}
		w.deleteRange(lo, hi)
		return
	case 0xff1b: // Escape
		if len(w.query) > 0 {
			w.setQuery(nil)
			w.rebuildList()
			w.paintAll()
		} else {
			w.close()
		}
		return
	case 0xff08: // BackSpace
		if lo == hi {
			lo = max(lo-1, 0)
		}
		w.deleteRange(lo, hi)
		return
	case 0xff0d, 0xff8d: // Return
		w.flushList()
		if w.selRow >= 0 && w.selRow < len(w.rows) {
			w.activate(w.selRow)
		} else if len(w.query) > 0 {
			w.activate(w.firstSelectable())
		}
		return
	case 0xff54, 0xff52: // Down, Up
		w.flushList()
		if ks == 0xff52 {
			w.moveSel(-1)
		} else {
			w.moveSel(1)
		}
		return
	case 0xff55, 0xff56: // Page Up/Down
		w.flushList()
		d := w.listHeight() / whAppRowH
		if ks == 0xff55 {
			d = -d
		}
		w.moveSel(d)
		return
	}
	var r rune
	switch {
	case ks >= 0x20 && ks <= 0x7e, ks >= 0xa0 && ks <= 0xff:
		r = rune(ks)
	case ks&0xff000000 == 0x01000000:
		r = rune(ks & 0xffffff)
	}
	if r != 0 {
		w.replaceSel([]rune{r})
	}
}

// ---- the search box as a small text field -----------------------------------------------

const whQueryMax = 300

func (w *whisker) setQuery(r []rune) {
	w.query = r
	w.qpos, w.qanc, w.listPending = len(r), len(r), false
}

func (w *whisker) selRange() (lo, hi int) {
	n := len(w.query)
	p, a := min(max(w.qpos, 0), n), min(max(w.qanc, 0), n)
	return min(p, a), max(p, a)
}

// charAt is the caret position (0..len) nearest to window x inside the search box.
func (w *whisker) charAt(px int) int {
	for i := 1; i <= len(w.query); i++ {
		prev := textWidth(string(w.query[:i-1]), 13)
		cur := textWidth(string(w.query[:i]), 13)
		if 40+(prev+cur)/2 > px {
			return i - 1
		}
	}
	return len(w.query)
}

// moveCaret moves the caret (extend: keep the anchor, so the text in between is selected) and repaints the box.
func (w *whisker) moveCaret(pos int, extend bool) {
	w.qpos = min(max(pos, 0), len(w.query))
	if !extend {
		w.qanc = w.qpos
	}
	w.put(w.paintSearch(), 0, whSearchY)
}

// replaceSel replaces the selection (or inserts at the caret) and re-runs the search.
func (w *whisker) replaceSel(ins []rune) {
	lo, hi := w.selRange()
	room := whQueryMax - (len(w.query) - (hi - lo))
	if len(ins) > room {
		ins = ins[:max(room, 0)]
	}
	q := append(append(append([]rune{}, w.query[:lo]...), ins...), w.query[hi:]...)
	w.query = q
	w.qpos, w.qanc = lo+len(ins), lo+len(ins)
	// the box shows the new text at once; the list follows when the typing pauses (backspacing through
	// a long query rebuilt and repainted the whole list for every key and felt sluggish)
	w.put(w.paintSearch(), 0, whSearchY)
	w.listPending = true
	w.listTok++
	tok := w.listTok
	time.AfterFunc(whListDelay, func() { ctlCmds <- "whisker-list:" + strconv.Itoa(tok) })
}

const whListDelay = 70 * time.Millisecond

// flushList brings the list up to date with the query now (before Enter, arrow keys and clicks use it).
func (w *whisker) flushList() {
	if w.listPending {
		w.listPending = false
		w.rebuildList()
		w.paintAll()
	}
}

func (w *whisker) listTick(tok int) {
	if w.isOpen && tok == w.listTok {
		w.flushList()
	}
}

func (w *whisker) deleteRange(lo, hi int) {
	if lo == hi {
		return
	}
	w.qpos, w.qanc = lo, hi
	w.replaceSel(nil)
}

// wordEdge is the start of the word before pos (dir < 0) or the end of the word after it.
func (w *whisker) wordEdge(pos, dir int) int {
	q := w.query
	inRange := func(i int) bool { return i >= 0 && i < len(q) }
	at := func(i int) rune { return q[i] } // i is checked by inRange
	step := 0
	if dir < 0 {
		step = -1
	}
	for inRange(pos+step) && at(pos+step) == ' ' {
		pos += dir
	}
	for inRange(pos+step) && at(pos+step) != ' ' {
		pos += dir
	}
	return pos
}

// ctrlKey: Ctrl+A select all, Ctrl+C/X/V clipboard, Ctrl+arrows by word. Other Ctrl combinations do nothing.
func (w *whisker) ctrlKey(ks xproto.Keysym) {
	lo, hi := w.selRange()
	switch ks {
	case 'a', 'A':
		w.qanc, w.qpos = 0, len(w.query)
		w.put(w.paintSearch(), 0, whSearchY)
	case 'c', 'C':
		copyClipboard(string(w.query[lo:hi]))
	case 'x', 'X':
		copyClipboard(string(w.query[lo:hi]))
		w.deleteRange(lo, hi)
	case 'v', 'V':
		if t := strings.Join(strings.Fields(pasteClipboard()), " "); t != "" {
			w.replaceSel([]rune(t))
		}
	case 0xff51:
		w.moveCaret(w.wordEdge(w.qpos, -1), false)
	case 0xff53:
		w.moveCaret(w.wordEdge(w.qpos, 1), false)
	}
}

// The clipboard goes through xclip (installed by the provisioning for Claude Code anyway).
func copyClipboard(s string) {
	if s == "" {
		return
	}
	cmd := exec.Command("xclip", "-selection", "clipboard", "-i")
	cmd.Stdin = strings.NewReader(s)
	cmd.Run() // xclip forks into the background to serve the selection
}

func pasteClipboard() string {
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, "xclip", "-selection", "clipboard", "-o").Output()
	if err != nil {
		return ""
	}
	return string(out)
}

// handle consumes events while the menu is open.
func (w *whisker) handle(ev xgb.Event) bool {
	if !w.isOpen {
		return false
	}
	switch e := ev.(type) {
	case xproto.ExposeEvent:
		if e.Window == w.win {
			if e.Count == 0 {
				w.flush(0, 0, whW, whH) // the back pixmap is always current; no repaint
			}
			return true
		}
	case xproto.KeyReleaseEvent:
		if w.isSuper(e.Detail) {
			w.superArmed, w.superRel = true, e.Time
		}
		return true
	case xproto.MappingNotifyEvent:
		if w.keymap != nil {
			setup := xproto.Setup(w.c)
			w.loadKeymap(byte(setup.MaxKeycode-setup.MinKeycode) + 1)
		}
		return true
	case xproto.KeyPressEvent:
		if w.isSuper(e.Detail) {
			if w.superArmed && e.Time != w.superRel {
				w.close() // the Windows key toggles the menu
			}
			return true
		}
		w.key(e.Detail, e.State)
		return true
	case xproto.MotionNotifyEvent:
		w.motion(int(e.RootX)-w.x, int(e.RootY)-w.y)
		return true
	case xproto.ButtonPressEvent:
		w.press(int(e.RootX)-w.x, int(e.RootY)-w.y, int(e.Detail))
		return true
	case xproto.ButtonReleaseEvent:
		w.dragging = false
		return true
	}
	return false
}

func (w *whisker) motion(px, py int) {
	if px < 0 || py < 0 || px >= whW || py >= whH {
		return
	}
	if c := w.ctx; c != nil {
		h := -1
		if px >= c.x && px < c.x+c.w && py >= c.y+3 && py < c.y+c.h-3 {
			h = (py - c.y - 3) / ctxRowH
		}
		if h != c.hover {
			c.hover = h
			w.paintCtx()
		}
		return
	}
	if w.dragging {
		w.dragY = py
		w.dragTick()
		return
	}
	row, cat, btn := -1, -1, -1
	switch {
	case py < whHeaderH:
		for i := range w.btnIcons {
			if image.Pt(px, py).In(btnRect(i)) {
				btn = i
			}
		}
	case px >= whListX && px < whListX+whListW && py >= whListTop && py < whListBottom:
		row = w.listRowAt(py)
	case px >= whCatX && px < whCatX+whCatW && py >= whListTop && py < whListBottom:
		cat = w.catAtY(py)
	}
	if btn != w.hoverBtn {
		w.hoverBtn = btn
		w.put(w.paintHeader(), 0, 0)
	}
	if row != w.hoverRow {
		w.hoverRow = row
		if row >= 0 {
			w.selRow, w.userSel = row, true
		}
		w.put(w.paintList(), whListX, whListTop)
	}
	if cat != w.hoverCat {
		w.hoverCat = cat
		hs := true
		if v := w.prop("hover-switch-category"); len(v) == 1 && v[0] == "false" {
			hs = false
		}
		w.catToken++
		if cat >= 0 && hs && len(w.query) == 0 && cat != w.catIdx {
			// opens only after the pointer rested here: crossing categories on the way to the list must not switch
			tok := w.catToken
			time.AfterFunc(whCatHover, func() { ctlCmds <- "whisker-cat:" + strconv.Itoa(tok) })
		}
		w.put(w.paintCats(), whCatX, whListTop)
	}
}

func (w *whisker) press(px, py, btn int) {
	w.flushList()
	if px < 0 || py < 0 || px >= whW || py >= whH {
		w.close() // click outside
		return
	}
	if w.ctx != nil {
		w.ctxPress(px, py, btn)
		return
	}
	inList := px >= whListX && px < whListX+whListW && py >= whListTop && py < whListBottom
	inCats := px >= whCatX && px < whCatX+whCatW && py >= whListTop && py < whListBottom
	switch btn {
	case 4, 5:
		d := -3 * whAppRowH
		if btn == 5 {
			d = -d
		}
		if inCats {
			w.scrollCats(d / 2)
			w.put(w.paintCats(), whCatX, whListTop)
		} else {
			w.scrollPane(w.paneAtY(py), d)
			w.hoverRow = w.listRowAt(py)
			w.put(w.paintList(), whListX, whListTop)
		}
	case 3:
		if py < whHeaderH && weatherText() != "" && px >= whWxX && px < btnRect(0).Min.X {
			w.openCtx(px, py, nil) // right-click on the weather readout
		} else if inList {
			if r := w.listRowAt(py); r >= 0 {
				if w.rows[r].kind == rowApp {
					w.openCtx(px, py, w.rows[r].e)
				}
			}
		}
	case 1:
		switch {
		case py < whHeaderH:
			for i := range w.btnIcons {
				if image.Pt(px, py).In(btnRect(i)) {
					w.runButton(i)
					return
				}
			}
		case inList && w.scrollbarPane(px, py) >= 0:
			w.dragStart(w.scrollbarPane(px, py), py)
		case inList:
			if r := w.listRowAt(py); r >= 0 {
				w.activate(r)
			}
		case py >= whSearchY && py < whSearchY+whSearchH && px >= 8 && px < whW-8 && w.valueHit == nil:
			w.moveCaret(w.charAt(px), false)
		case inCats:
			if c := w.catAtY(py); c >= 0 {
				w.setQuery(nil)
				w.catIdx = c
				w.rebuildList()
				w.paintAll()
			}
		}
	}
}

// whiskerCtx is the small right-click menu of an application row. It is painted inside
// the Whisker window (the pointer grab is ours, a separate popup would fight over it).
type whiskerCtx struct {
	x, y, w, h int
	e          *appmenu.Entry
	labels     []string
	hover      int
}

const ctxRowH = 26

func (w *whisker) isFavorite(id string) bool {
	for _, f := range w.favIDs {
		if f == id {
			return true
		}
	}
	return false
}

func (w *whisker) openCtx(px, py int, e *appmenu.Entry) {
	c := &whiskerCtx{e: e, hover: -1}
	if e == nil { // the weather readout in the header
		c.labels = []string{tr("Weather Settings…")}
	} else {
		fav := tr("Add to Favorites")
		if w.isFavorite(e.ID) {
			fav = tr("Remove from Favorites")
		}
		c.labels = []string{fav, tr("Add to Desktop"), tr("Add to Panel")}
	}
	for _, l := range c.labels {
		c.w = max(c.w, textWidth(l, 13)+28)
	}
	c.h = len(c.labels)*ctxRowH + 6
	c.x = min(px, whW-c.w-2)
	c.y = min(py, whH-c.h-2)
	w.ctx = c
	w.paintCtx()
}

func (w *whisker) closeCtx() {
	if w.ctx != nil {
		w.ctx = nil
		w.paintAll()
	}
}

func (w *whisker) paintCtx() {
	c := w.ctx
	img := image.NewRGBA(image.Rect(0, 0, c.w, c.h))
	rect(img, img.Bounds(), whBg)
	frame(img, img.Bounds(), whBorder)
	for i, l := range c.labels {
		y := 3 + i*ctxRowH
		ink := whInk
		if i == c.hover {
			rect(img, image.Rect(2, y, c.w-2, y+ctxRowH), menuHilite)
			ink = menuWhite
		}
		textAt(img, 14, y+5, l, ink, false, 13, 0)
	}
	w.put(img, c.x, c.y)
}

// ctxPress handles a click while the context menu is open; always consumes it.
func (w *whisker) ctxPress(px, py, btn int) {
	c := w.ctx
	if btn == 1 && px >= c.x && px < c.x+c.w && py >= c.y+3 && py < c.y+c.h-3 {
		i := (py - c.y - 3) / ctxRowH
		if i >= 0 && i < len(c.labels) {
			w.ctx = nil
			w.ctxAction(c.e, i)
			return
		}
	}
	w.closeCtx()
}

func (w *whisker) ctxAction(e *appmenu.Entry, i int) {
	if e == nil {
		w.close()
		home, _ := os.UserHomeDir()
		run(exec.Command(filepath.Join(home, ".local/bin/cyberbeest-settings.py"), "--tab=weather"))
		return
	}
	switch i {
	case 0:
		var ids []string
		if w.isFavorite(e.ID) {
			for _, f := range w.favIDs {
				if f != e.ID {
					ids = append(ids, f)
				}
			}
		} else {
			ids = append(append(ids, w.favIDs...), e.ID)
		}
		w.favIDs = ids
		go setXfconfArray("/plugins/plugin-"+whiskerID+"/favorites", ids)
		if len(w.query) == 0 && w.catIdx == catQuick {
			w.rebuildList()
		}
	case 1:
		home, _ := os.UserHomeDir()
		dst := filepath.Join(home, "Desktop", filepath.Base(e.File))
		if data, err := os.ReadFile(e.File); err == nil {
			os.MkdirAll(filepath.Dir(dst), 0o755)
			os.WriteFile(dst, data, 0o755)
		}
	case 2:
		go addLauncher(e.File)
	}
	w.paintAll()
}

func textWidth(s string, px float64) int {
	return gfx.Measure([]gfx.Span{{Text: s, Scale: 1, Color: whInk}}, px).W
}

func (w *whisker) isSuper(code xproto.Keycode) bool {
	i := int(code-w.minKC) * w.kpc
	if w.kpc == 0 || i < 0 || i >= len(w.keymap) {
		return false
	}
	ks := w.keymap[i]
	return ks == 0xffeb || ks == 0xffec // Super_L, Super_R
}

// superHeld reports whether a Super key is physically down right now (the menu was
// probably opened by it, and that press must not close it again).
func (w *whisker) superHeld() bool {
	r, err := xproto.QueryKeymap(w.c).Reply()
	if err != nil {
		return false
	}
	for code := int(w.minKC); code < 256; code++ {
		if r.Keys[code/8]&(1<<(code%8)) != 0 && w.isSuper(xproto.Keycode(code)) {
			return true
		}
	}
	return false
}
