// Application shell: hash routing between the home screen and the modes, and the cross-mode activity bar.
//
// Routes:  #/ (home)   #/<mode>   #/<mode>/<section id> (deep link, scrolls to the section)
// Older links a feature script reads itself (its own hash shape) are listed in LEGACY: the shell shows their
// mode and leaves the hash untouched, so the script still finds its id in location.hash.
// Every mode stays in the DOM and is only hidden, so a running job, an audio element or a half-typed form in a
// mode keeps going while another mode is open. Sections may rely on that.
//
// Public API for section scripts (window.Teacher):
//   Teacher.activity.set(key, { label, href } | null)  show/clear a long-running job in the bar on every mode;
//                                                       href is a hash route that resumes it, e.g. "#/docs/docintel"
//   Teacher.go(route)                                  navigate, e.g. Teacher.go("#/library/listen")
//   Teacher.onShow(modeId, fn)                         call fn when that mode becomes visible
//   Teacher.t(key, {n: 2})                             a shell string from ui_strings.py ({name} placeholders filled)
//
// File inputs inside the modes get a Hungarian "Fájl kiválasztása" button and file name (the browser's own
// "Choose File / No file chosen" follows the browser language, not the page); the input keeps its id and events.
(() => {
  const strings = JSON.parse(document.getElementById("shell-strings").textContent);
  const appTitle = document.body.dataset.appTitle || document.title;
  const views = new Map([...document.querySelectorAll("[data-view]")].map((node) => [node.dataset.view, node]));
  const showHooks = new Map();
  const activityEl = document.getElementById("activity");
  const activities = new Map();
  let current = null;
  const LEGACY = [
    [/^#di-job=\d+$/, "docs", "docintel"],
    [/^#listen-\d+$/, "library", "listen"],
    [/^#meeting=[0-9a-f]{32}$/, "meetings", "meetings"],
  ];

  function parse(hash) {
    const legacy = LEGACY.find(([pattern]) => pattern.test(hash));
    if (legacy && views.has(legacy[1])) return { mode: legacy[1], section: legacy[2] };
    const parts = hash.replace(/^#\/?/, "").split("/").filter(Boolean);
    const mode = parts[0] || "home";
    return views.has(mode) ? { mode, section: parts[1] || "" } : { mode: "home", section: "", invalid: Boolean(parts[0]) };
  }

  function route() {
    const { mode, section, invalid } = parse(window.location.hash);
    if (invalid) {
      // Unknown or not permitted (e.g. admin for a normal user): go home without leaving a dead history entry.
      history.replaceState(null, "", "#/");
    }
    const changed = mode !== current;
    views.forEach((node, id) => { node.hidden = id !== mode; });
    document.body.dataset.view = mode;
    const view = views.get(mode);
    const title = mode === "home" ? "" : view.dataset.title;
    document.getElementById("appbar-title").textContent = title;
    document.title = title ? `${title} – ${appTitle}` : appTitle;
    document.querySelectorAll("[data-mode-link]").forEach((link) => {
      if (link.closest("#modebar")) {
        const active = link.dataset.modeLink === mode;
        link.classList.toggle("active", active);
        if (active) link.setAttribute("aria-current", "page"); else link.removeAttribute("aria-current");
        if (active && changed) link.scrollIntoView({ inline: "center", block: "nearest" });
      }
    });
    const target = section ? document.getElementById(section) : null;
    if (target && view.contains(target)) {
      target.scrollIntoView({ block: "start" });
    } else if (changed) {
      window.scrollTo(0, 0);
      const heading = view.querySelector(".mode-title") || view.querySelector("h1");
      if (heading) heading.focus({ preventScroll: true });
    }
    current = mode;
    if (changed && showHooks.has(mode)) showHooks.get(mode).forEach((fn) => fn());
  }

  function renderActivity() {
    activityEl.textContent = "";
    activities.forEach((entry, key) => {
      const li = document.createElement("li");
      li.dataset.key = key;
      const link = document.createElement("a");
      link.href = entry.href || "#/";
      const label = document.createElement("span");
      label.className = "activity-label";
      label.textContent = entry.label;
      const resume = document.createElement("span");
      resume.className = "activity-resume";
      resume.textContent = strings["activity.resume"];
      link.append(label, resume);
      li.append(link);
      activityEl.append(li);
    });
    activityEl.hidden = activities.size === 0;
  }

  function t(key, vars = {}) {
    return String(strings[key] || key).replace(/\{(\w+)\}/g, (match, name) => (name in vars ? vars[name] : match));
  }

  function enhanceFileInputs() {
    const valueProp = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
    document.querySelectorAll('.mode input[type="file"]').forEach((input) => {
      if (input.closest(".button-like")) return; // already a styled picker button of its own
      const wrap = document.createElement("span");
      wrap.className = "file-pick";
      const button = document.createElement("button");
      button.type = "button";
      button.className = "secondary";
      button.textContent = t("file.choose");
      // Name the button after the field ("Felvétel: Fájl kiválasztása") and leave the 1px native input out of the tree.
      const label = input.labels && input.labels[0];
      const fieldName = label ? [...label.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent.trim()).join(" ").trim() : "";
      if (fieldName) button.setAttribute("aria-label", `${fieldName}: ${t("file.choose")}`);
      input.setAttribute("aria-hidden", "true");
      const name = document.createElement("span");
      name.className = "file-pick-name";
      wrap.append(button, name);
      input.classList.add("file-native");
      input.tabIndex = -1;
      input.after(wrap);
      const sync = () => {
        const files = input.files;
        name.textContent = files && files.length ? [...files].map((file) => file.name).join(", ") : t("file.none");
        button.disabled = input.disabled;
      };
      button.addEventListener("click", () => input.click());
      input.addEventListener("change", sync);
      // Scripts clear the input after an upload by assigning .value: keep the shown name in step.
      Object.defineProperty(input, "value", {
        get() { return valueProp.get.call(this); },
        set(v) { valueProp.set.call(this, v); sync(); },
      });
      new MutationObserver(sync).observe(input, { attributes: true, attributeFilter: ["disabled"] });
      sync();
    });
  }

  window.Teacher = {
    t,
    activity: {
      has(key) { return activities.has(key); },
      set(key, entry) {
        const before = activities.get(key);
        if (!entry) activities.delete(key);
        else activities.set(key, entry);
        const after = activities.get(key);
        if (!before !== !after || (before && (before.label !== after.label || before.href !== after.href))) renderActivity();
      },
    },
    go(target) { window.location.hash = target; },
    onShow(modeId, fn) {
      if (!showHooks.has(modeId)) showHooks.set(modeId, []);
      showHooks.get(modeId).push(fn);
      if (current === modeId) fn();
    },
  };

  enhanceFileInputs();
  window.addEventListener("hashchange", route);
  route();
})();
