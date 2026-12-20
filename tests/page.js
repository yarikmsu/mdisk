// Runs the review page's own script on a small stand-in for a browser window, then one scenario.
// node page.js <review.html> <scenario>; prints the choices sent to the server as JSON.
const fs = require("fs");
const HEADER = 50, CARD = { width: 400, height: 200 };
const timers = [], sent = [];

class Element {
  constructor(tag) {
    Object.assign(this, { tag, children: [], className: "", attributes: {}, style: {}, textContent: "" });
    const names = () => this.className.split(" ").filter(Boolean);
    this.classList = { contains: n => names().includes(n), add: n => { this.className = [...names(), n].join(" "); },
                       remove: n => { this.className = names().filter(x => x !== n).join(" "); } };
  }
  append(...children) { for (const c of children) { this.children.push(c); if (c instanceof Element) c.parent = this; } }
  replaceChildren(...children) { this.children = []; this.append(...children); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  blur() {}
  scrollIntoView() {}
  all(test) { return this.children.filter(c => c instanceof Element).flatMap(c => [...(test(c) ? [c] : []), ...c.all(test)]); }
  closest() { let e = this; while (e && e.tag !== "button" && !e.classList.contains("pic")) e = e.parent; return e || null; }
  get place() { return ids.cards.children.indexOf(this); }
  get across() { return Math.max(1, Math.floor(window.innerWidth / CARD.width)); }
  get offsetWidth() { return this === ids.cards ? this.across * CARD.width : CARD.width; }
  get offsetTop() { return HEADER + Math.floor(this.place / this.across) * CARD.height; }
  getBoundingClientRect() {
    return this.tag === "header" ? { top: 0, bottom: HEADER } : { top: this.offsetTop, bottom: this.offsetTop + CARD.height };
  }
  click() { for (let e = this, path = []; ; e = e.parent) { if (!e) { path.forEach(x => x.onclick?.({ target: this })); return; } path.push(e); } }
}

const ids = {};
const window = { innerWidth: 1200, innerHeight: 700 }, listeners = {};
const listen = (name, run) => { listeners[name] = run; };
const classes = { ".card": c => c.classList.contains("card"), ".card.focus": c => c.classList.contains("card") && c.classList.contains("focus"),
                  ".card, .done": c => c.classList.contains("card") || c.classList.contains("done") };
const header = new Element("header");
const document = {
  createElement: tag => new Element(tag), addEventListener: listen,
  getElementById: id => ids[id] ??= new Element("div"),
  querySelectorAll: name => ids.cards.all(classes[name]),
  querySelector: name => name === "header" ? header : ids.cards.all(classes[name])[0] ?? null,
};
document.getElementById("cards");

const photo = (n, more = {}) => ({ n, key: `k${n}`, name: `${n}.JPG`, folder: "", kind: "photo", size: 1, pixels: 100, shown: "",
  library: { name: "x", shown: "", size: 1, pixels: 100 }, has_cloud: true, has_library: true, mean: 0, same: true,
  bigger: false, single_frame: true, choice: "", by: "", ...more });
const scenario = process.argv[3];
const rows = {
  bulk: [photo(0), photo(1, { kind: "video", pixels: null, bigger: true, single_frame: false }),
         photo(2, { pixels: null, bigger: true }), photo(3, { single_frame: false }), photo(4, { same: false })],
  saving: [photo(0)],
}[scenario] ?? Array.from({ length: 12 }, (_, n) => photo(n));
let releaseFirst, saves = 0;
const fetch = async (path, options) => {
  if (options) {
    const body = JSON.parse(options.body);
    if (["ordered", "saveFailure", "saving"].includes(scenario) && ++saves === 1) {
      await new Promise(resolve => { releaseFirst = resolve; });
    }
    sent.push([path, body.keys ?? body.n, body.choice ?? body.side]);
    if (scenario === "saveFailure" && saves === 2 && body.choice === "") {
      return { ok: false, json: async () => ({ error: "Could not save" }) };
    }
  }
  return { ok: true, json: async () => path === "rows" ? rows : { ok: true } };
};

const script = fs.readFileSync(process.argv[2], "utf8").match(/<script>([^]*)<\/script>/)[1];
const names = ["document", "fetch", "addEventListener", "scrollTo", "setTimeout", "clearTimeout"];
// innerHeight changes in a scenario, so it is looked up each time instead of passed once
new Function(...names, "window", `with (window) { ${script} }`)(
  document, fetch, listen, () => {}, run => timers.push(run), () => {}, window);

const press = (key, more = {}) => listeners.keydown({ key, code: "", preventDefault() {}, ...more });
const cards = () => ids.cards.children;
const inside = (card, test) => card.all(test)[0];
const scenarios = {
  bulk() { press("D", { shiftKey: true }); },
  picture() { inside(cards()[3], c => c.classList.contains("pic")).click(); press("x"); press("d"); },
  button() { inside(cards()[4], c => c.textContent === "Open in Photos").click(); press("d"); },
  marked() { inside(cards()[2], c => c.textContent === "Import").click(); press("u"); },
  saving() {
    press("d");
    ids.tabs.children.find(tab => tab.textContent.startsWith("To decide")).click();
  },
  resize() {
    for (let n = 0; n < 4; n++) press("ArrowRight");
    Object.assign(window, { innerWidth: 800, innerHeight: 300 });
    listeners.resize();
    timers.pop()();
    press("d");
  },
};
const saveStatus = () => [ids.saveStatus?.textContent, cards()[0].textContent.includes("Press Ctrl-C")];
setImmediate(() => {
  (scenarios[scenario] ?? scenarios.marked)();
  setImmediate(() => {
    const pending = scenario === "saving" ? saveStatus() : [];
    releaseFirst?.();
    setImmediate(() => {
      if (scenario === "saving") console.log(JSON.stringify([...pending, ...saveStatus()]));
      else console.log(JSON.stringify(scenario === "saveFailure" ? rows[2].choice : sent));
    });
  });
});
