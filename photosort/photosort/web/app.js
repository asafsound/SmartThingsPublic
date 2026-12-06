/* PhotoSort review page. Plain JS, no build step. */
(() => {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = text;
    return n;
  };
  const api = (p, body) => fetch(p, body ? {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  } : undefined).then(r => r.json());
  const fmtN = n => (n || 0).toLocaleString("he-IL");
  const fmtB = b => {
    if (!b) return "0";
    const u = ["B", "KB", "MB", "GB", "TB"]; let i = 0;
    while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; }
    return (b >= 100 ? b.toFixed(0) : b.toFixed(1)) + " " + u[i];
  };
  const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)").matches;

  const STATUS = [
    { key: "best", name: "נבחרות ★4–5", color: "#fbbf24" },
    { key: "good", name: "טובות ★2–3", color: "#34d399" },
    { key: "ok", name: "רגילות ★1", color: "#60a5fa" },
    { key: "alt", name: "חלופות ברצף", color: "#a78bfa" },
    { key: "reject", name: "לסינון", color: "#f87171" },
    { key: "dup", name: "כפולות", color: "#fb923c" },
  ];
  const STATUS_HE = { best: "נבחרת", good: "טובה", ok: "רגילה", alt: "חלופה", reject: "לסינון", dup: "כפולה", error: "שגיאה" };

  const state = { summary: null, filter: "all", sort: "time", offset: 0, total: 0, items: [], lb: null, topicLabels: {} };

  /* ---------------- summary + tiles ---------------- */
  async function loadSummary() {
    const s = await api("/api/summary");
    state.summary = s;
    (s.topics || []).forEach(([k, label]) => { state.topicLabels[k] = label; });
    renderStats(s);
    return s;
  }

  function renderStats(s) {
    const box = $("#stats"); box.replaceChildren();
    const st = s.status || {};
    const items = [
      [fmtN(s.files), "קבצים"], [fmtN(s.shots), "צילומים"], [fmtN(s.pairs), "זוגות RAW+JPEG"],
      [fmtN(st.best), "נבחרות"], [fmtN(st.reject), "לסינון"], [fmtN(s.bursts), "רצפים"],
      [fmtN(st.dup), "כפולות"], [fmtB(s.reclaim_bytes), "אפשר לפנות"],
    ];
    for (const [v, l] of items) {
      const d = el("div", "stat"); d.append(el("b", null, v), el("span", null, l)); box.append(d);
    }
    const p = s.pending || {};
    const waiting = (p.metadata || 0) + (p.analysis || 0);
    $("#stageCaption").textContent = s.analysed === 0
      ? "עוד לא נותחו תמונות. הריצו בטרמינל: photosort run <תיקייה>"
      : (waiting ? `נותחו ${fmtN(s.analysed)} · עוד ${fmtN(waiting)} בתור` : `${fmtN(s.analysed)} צילומים נותחו`)
        + (s.ai ? "" : " · בלי ציון אסתטי (שלב ה-AI לא רץ)");
  }

  const tileEls = {};
  function renderTiles(s) {
    const left = $("#statusTiles"), right = $("#topicTiles");
    left.replaceChildren(el("h3", null, "החלטות"));
    right.replaceChildren(el("h3", null, s.ai && s.topics.length ? "נושאים" : "לפי שנה"));
    for (const t of STATUS) {
      left.append(makeTile(t.key, t.name, t.color, (s.status || {})[t.key] || 0));
    }
    if (s.ai && s.topics.length) {
      s.topics.slice(0, 9).forEach(([k, label, n], i) =>
        right.append(makeTile("topic:" + k, label, `hsl(${(i * 47 + 180) % 360} 80% 65%)`, n)));
    } else {
      s.years.slice(-9).reverse().forEach(([y, n], i) =>
        right.append(makeTile("year:" + y, y, `hsl(${(i * 47 + 180) % 360} 80% 65%)`, n)));
    }
  }

  function makeTile(key, name, color, count) {
    const b = el("button", "tile");
    const nm = el("span", "t-name"); const dot = el("span", "dot"); dot.style.background = color;
    nm.append(dot, el("span", null, name));
    const c = el("span", "t-count", "0");
    b.append(nm, c);
    b.addEventListener("click", () => { setFilter(key); $("#browser").scrollIntoView({ behavior: "smooth" }); });
    tileEls[key] = { btn: b, count: c, target: count, shown: 0, color };
    return b;
  }

  function setTileCounts(fraction) {
    for (const k in tileEls) {
      const t = tileEls[k];
      const f = typeof fraction === "function" ? fraction(k) : fraction;
      const v = Math.round(t.target * Math.min(1, f));
      if (v !== t.shown) { t.shown = v; t.count.textContent = fmtN(v); }
    }
  }

  /* ---------------- vortex animation ---------------- */
  const canvas = $("#vortex"), ctx = canvas.getContext("2d");
  const vx = { cards: [], mode: "spin", t0: performance.now(), arrived: {}, perTile: {}, flyStart: 0, done: false };

  function sizeCanvas() {
    const r = $("#hero").getBoundingClientRect();
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    canvas.width = Math.round(r.width * dpr); canvas.height = Math.round(r.height * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  function geom() {
    const hero = $("#hero").getBoundingClientRect(), st = $("#stage").getBoundingClientRect();
    const cx = st.left - hero.left + st.width / 2;
    const top = st.top - hero.top + 34, bottom = st.bottom - hero.top - 78;
    const rMax = Math.min(st.width * 0.42, 240), rMin = rMax * 0.1;
    return { cx, top, bottom, rMax, rMin, hero };
  }

  async function loadSample() {
    const n = innerWidth < 700 ? 90 : 170;
    const list = await api("/api/sample?n=" + n);
    vx.cards = list.map((s, i) => {
      const img = new Image(); img.decoding = "async"; img.src = s.thumb;
      const h = Math.pow(Math.random(), 0.8);
      return { ...s, img, h, a0: Math.random() * Math.PI * 2, wob: Math.random() * 6.28, i };
    });
    vx.perTile = {};
    vx.cards.forEach(c => { vx.perTile[c.status] = (vx.perTile[c.status] || 0) + 1; });
  }

  function vortexPos(c, t, g) {
    const r = g.rMin + (g.rMax - g.rMin) * Math.pow(c.h, 1.5);
    const a = c.a0 + t * 0.00055 * (1.7 - c.h * 0.9);
    const z = Math.sin(a);
    const y = g.bottom - c.h * (g.bottom - g.top) + Math.sin(t * 0.0015 + c.wob) * 3;
    const s = (0.62 + 0.38 * (z + 1) / 2) * (0.65 + 0.55 * c.h);
    return { x: g.cx + r * Math.cos(a), y, z, s, rot: Math.cos(a) * 0.35 + Math.sin(c.wob) * 0.12, alpha: 0.45 + 0.55 * (z + 1) / 2 };
  }

  function drawCard(c, p) {
    const w = 40 * p.s, h = w * 0.72;
    ctx.save();
    ctx.globalAlpha = p.alpha;
    ctx.translate(p.x, p.y); ctx.rotate(p.rot);
    ctx.fillStyle = "#f4f7fb";
    ctx.shadowColor = "rgba(0,0,0,.45)"; ctx.shadowBlur = 6 * p.s;
    ctx.fillRect(-w / 2 - 2, -h / 2 - 2, w + 4, h + 4);
    ctx.shadowBlur = 0;
    if (c.img.complete && c.img.naturalWidth) {
      const iw = c.img.naturalWidth, ih = c.img.naturalHeight, ir = iw / ih, r = w / h;
      let sw = iw, sh = ih, sx = 0, sy = 0;
      if (ir > r) { sw = ih * r; sx = (iw - sw) / 2; } else { sh = iw / r; sy = (ih - sh) / 2; }
      ctx.drawImage(c.img, sx, sy, sw, sh, -w / 2, -h / 2, w, h);
    } else {
      ctx.fillStyle = "#1e293b"; ctx.fillRect(-w / 2, -h / 2, w, h);
    }
    ctx.restore();
  }

  function drawRings(t, g, front, fade) {
    const n = 7;
    for (let k = 0; k < n; k++) {
      const h = k / (n - 1);
      const r = (g.rMin + (g.rMax - g.rMin) * Math.pow(h, 1.5)) * 1.12 + 6;
      const y = g.bottom - h * (g.bottom - g.top);
      ctx.save();
      ctx.strokeStyle = `rgba(34,211,238,${(front ? 0.75 : 0.3) * fade})`;
      ctx.lineWidth = front ? 2 : 1.4;
      ctx.shadowColor = "rgba(34,211,238,.9)"; ctx.shadowBlur = front ? 12 : 6;
      ctx.setLineDash([r * 0.5, r * 0.18]);
      ctx.lineDashOffset = -t * 0.04 * (1 + k * 0.15);
      ctx.beginPath();
      ctx.ellipse(g.cx, y, r, r * 0.2, 0, front ? 0 : Math.PI, front ? Math.PI : Math.PI * 2);
      ctx.stroke();
      ctx.restore();
    }
    // glow at the base
    if (front) return;
    ctx.save();
    ctx.translate(g.cx, g.bottom + 12); ctx.scale(1, 0.32);
    const grd = ctx.createRadialGradient(0, 0, 0, 0, 0, g.rMax * 0.9);
    grd.addColorStop(0, `rgba(34,211,238,${0.35 * fade})`); grd.addColorStop(1, "rgba(34,211,238,0)");
    ctx.fillStyle = grd; ctx.beginPath(); ctx.arc(0, 0, g.rMax * 0.9, 0, Math.PI * 2); ctx.fill();
    ctx.restore();
  }

  function tileCenter(key, g) {
    const t = tileEls[key];
    if (!t) return { x: g.cx, y: g.bottom };
    const r = t.btn.getBoundingClientRect();
    return { x: r.left - g.hero.left + r.width / 2, y: r.top - g.hero.top + r.height / 2 };
  }

  const ease = x => x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2;

  function frame(now) {
    const g = geom();
    const t = now - vx.t0;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    if (vx.mode === "spin") {
      drawRings(t, g, false, 1);
      const ps = vx.cards.map(c => [c, vortexPos(c, t, g)]).sort((a, b) => a[1].z - b[1].z);
      ps.forEach(([c, p]) => drawCard(c, p));
      drawRings(t, g, true, 1);
    } else if (vx.mode === "fly") {
      const ft = now - vx.flyStart;
      const fade = Math.max(0, 1 - ft / 1600);
      if (fade > 0) { drawRings(t, g, false, fade); }
      let flying = 0;
      const ps = [];
      for (const c of vx.cards) {
        const start = c.order * 9;
        const dur = 900;
        const k = (ft - start) / dur;
        if (k <= 0) { const p = vortexPos(c, t, g); ps.push([c, p]); flying++; continue; }
        if (!c.from) c.from = vortexPos(c, t, g);
        if (k >= 1) {
          if (!c.landed) {
            c.landed = true;
            vx.arrived[c.status] = (vx.arrived[c.status] || 0) + 1;
            const te = tileEls[c.status];
            if (te) { te.btn.classList.add("pulse"); clearTimeout(te.pt); te.pt = setTimeout(() => te.btn.classList.remove("pulse"), 220); }
          }
          continue;
        }
        flying++;
        const e = ease(k), to = tileCenter(c.status, g), f = c.from;
        const mx = (f.x + to.x) / 2, my = Math.min(f.y, to.y) - 80;
        const x = (1 - e) * (1 - e) * f.x + 2 * (1 - e) * e * mx + e * e * to.x;
        const y = (1 - e) * (1 - e) * f.y + 2 * (1 - e) * e * my + e * e * to.y;
        ps.push([c, { x, y, z: 2, s: f.s * (1 - e * 0.55) + 0.2, rot: f.rot * (1 - e), alpha: 1 - e * 0.35 }]);
      }
      ps.sort((a, b) => a[1].z - b[1].z).forEach(([c, p]) => drawCard(c, p));
      if (fade > 0) drawRings(t, g, true, fade);
      const total = vx.cards.length || 1;
      const landed = vx.cards.filter(c => c.landed).length;
      setTileCounts(k => k.startsWith("topic:") || k.startsWith("year:")
        ? ease(Math.min(1, ft / (total * 9 + 900)))
        : (vx.perTile[k] ? (vx.arrived[k] || 0) / vx.perTile[k] : Math.min(1, landed / total)));
      if (!flying) finishSort();
    }
    if (vx.mode !== "done") requestAnimationFrame(frame);
  }

  function startSort() {
    if (vx.mode === "fly") return;
    if (vx.mode === "done") { // replay
      vx.cards.forEach(c => { c.landed = false; c.from = null; });
      vx.arrived = {}; setTileCounts(0);
      $("#hero").classList.remove("done");
      requestAnimationFrame(sizeCanvas);
      vx.mode = "spin"; requestAnimationFrame(frame);
      $("#sortBtn").innerHTML = "<span>✦</span> מיין";
      return;
    }
    if (reduceMotion || !vx.cards.length) { finishSort(); return; }
    const order = vx.cards.map((_, i) => i).sort(() => Math.random() - 0.5);
    order.forEach((ci, k) => { vx.cards[ci].order = k; });
    vx.flyStart = performance.now();
    vx.mode = "fly";
    $("#sortBtn").disabled = true;
  }

  function renderResult() {
    const s = state.summary, st = s.status || {};
    const box = $("#stageResult"); box.replaceChildren();
    box.append(el("div", "big", fmtN(st.best || 0) + " נבחרות"),
      el("div", "line", `מתוך ${fmtN(s.analysed)} צילומים · ${fmtN(st.reject || 0)} לסינון · ${fmtN((st.alt || 0) + (st.dup || 0))} חלופות וכפולות · ${fmtB(s.reclaim_bytes)} אפשר לפנות`));
  }

  function finishSort() {
    vx.mode = "done";
    renderResult();
    $("#hero").classList.add("done");
    requestAnimationFrame(sizeCanvas);
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    setTileCounts(1);
    const b = $("#sortBtn"); b.disabled = false; b.innerHTML = "<span>↻</span> שוב";
  }

  /* ---------------- browser grid ---------------- */
  function renderChips() {
    const s = state.summary, st = s.status || {};
    const box = $("#chips"); box.replaceChildren();
    const list = [["all", "הכל", s.analysed], ...STATUS.map(x => [x.key, x.name.replace(/ ★.*/, ""), st[x.key] || 0])];
    if (st.error) list.push(["error", "לא נקראו", st.error]);
    if (state.filter.includes(":") && !list.some(x => x[0] === state.filter)) {
      const [kind, v] = state.filter.split(":");
      list.push([state.filter, kind === "topic" ? (state.topicLabels[v] || v) : v, null]);
    }
    for (const [k, name, n] of list) {
      const c = el("button", "chip" + (state.filter === k ? " active" : ""), name);
      if (n !== null && n !== undefined) c.append(el("small", null, fmtN(n)));
      c.addEventListener("click", () => setFilter(k));
      box.append(c);
    }
    Object.entries(tileEls).forEach(([k, t]) => t.btn.classList.toggle("active", k === state.filter));
    const hints = {
      reject: "מה שהכלי מציע לסנן: מטושטשות, שרופות או שחורות. כדאי לעבור לפני מחיקה, כי לפעמים טשטוש מכוון (פנינג, תנועה) נראה כמו טעות.",
      alt: "תמונות מתוך רצף שבו נבחרו תמונות אחרות. ברצף ארוך נבחרות עד 3, אם הן כמעט טובות כמו הטובה ביותר ושונות זו מזו. פתחו תמונה ולחצו K כדי להוסיף אותה לנבחרות או להוציא אותה.",
      dup: "קבצים זהים שנמצאים ביותר ממקום אחד, או אותה חשיפה שיובאה פעמיים.",
      best: "הצילומים החזקים בספרייה: חדים, חשופים טוב, ועם הציון האסתטי הגבוה ביותר.",
    };
    $("#hint").textContent = hints[state.filter] || "";
  }

  function setFilter(f) { state.filter = f; state.offset = 0; loadShots(true); }

  async function loadShots(reset) {
    if (reset) { state.items = []; state.offset = 0; $("#grid").replaceChildren(); }
    renderChips();
    const r = await api(`/api/shots?filter=${encodeURIComponent(state.filter)}&sort=${state.sort}&offset=${state.offset}&limit=120`);
    state.total = r.total;
    const start = state.items.length;
    state.items.push(...r.items);
    r.items.forEach((s, i) => $("#grid").append(card(s, start + i)));
    state.offset += r.items.length;
    $("#more").hidden = state.items.length >= state.total;
  }

  function starsEl(n) {
    const s = el("span", "stars");
    for (let i = 1; i <= 5; i++) s.append(el("span", i <= n ? "" : "off", "★"));
    return s;
  }

  function card(s, idx) {
    const c = el("div", "card" + (s.reject ? " is-reject" : ""));
    c.dataset.id = s.id;
    const img = el("img"); img.loading = "lazy"; img.alt = s.name; if (s.thumb) img.src = s.thumb;
    const badges = el("div", "badges");
    badges.append(s.reject ? el("span", "badge reject", "לסינון") : starsEl(s.rating));
    const right = el("span");
    if (s.status === "alt") right.append(el("span", "badge alt", `רצף ${s.burst_size}`));
    if (s.status === "dup") right.append(el("span", "badge dup", "כפולה"));
    if (s.user) right.append(el("span", "badge user", "ידני"));
    badges.append(right);
    const why = el("div", "why", [...s.reasons.slice(0, 2), ...s.tags.slice(0, 2).map(t => state.topicLabels[t] || t)].join(" · ") || s.name);
    c.append(img, badges, why);
    c.addEventListener("click", () => openLb(state.items.findIndex(x => x.id === s.id)));
    return c;
  }

  function refreshCard(s) {
    const i = state.items.findIndex(x => x.id === s.id);
    if (i < 0) return;
    state.items[i] = s;
    const old = $(`.card[data-id="${s.id}"]`);
    if (old) old.replaceWith(card(s, i));
  }

  /* ---------------- lightbox ---------------- */
  const lb = $("#lb");
  function fmtShutter(v) { if (!v) return ""; return v >= 1 ? v.toFixed(v >= 10 ? 0 : 1) + "s" : "1/" + Math.round(1 / v) + "s"; }

  function openLb(i, shot) {
    const s = shot || state.items[i];
    if (!s) return;
    state.lb = { index: shot ? state.items.findIndex(x => x.id === shot.id) : i, shot: s };
    lb.hidden = false; document.body.style.overflow = "hidden";
    const img = $("#lbImg");
    img.src = s.thumb || "";
    const full = new Image();
    full.onload = () => { if (state.lb && state.lb.shot.id === s.id) img.src = full.src; };
    full.src = "/api/preview/" + s.id;
    $("#lbName").textContent = s.name;
    const meta = $("#lbMeta"); meta.replaceChildren();
    const line = (label, value) => { if (!value) return; const d = el("div"); d.append(el("span", null, label + ": "), el("b", null, value)); meta.append(d); };
    line("צולם", s.taken ? s.taken.replace("T", " ").slice(0, 19) : "");
    line("מצלמה", [s.camera, s.lens].filter(Boolean).join(" · "));
    line("הגדרות", [s.aperture && "f/" + s.aperture, fmtShutter(s.shutter), s.iso && "ISO " + Math.round(s.iso), s.focal && Math.round(s.focal) + "mm"].filter(Boolean).join("  "));
    line("קבצים", [s.raw && "RAW", s.jpeg && "JPEG"].filter(Boolean).join(" + "));
    line("החלטה", STATUS_HE[s.status] + (s.user ? " (ידני)" : ""));
    if (s.score != null) line("ציון", Math.round(s.score * 100) + "/100" + (s.aesthetic != null ? ` · אסתטי ${s.aesthetic.toFixed(1)}/10` : ""));
    if (s.existing_rating > 0) line("דירוג קיים מ-Lightroom", "★".repeat(s.existing_rating) + " (יישמר)");
    line("תיקייה", s.dir);

    const rate = $("#lbRate"); rate.replaceChildren();
    for (let n = 0; n <= 5; n++) {
      const b = el("button", !s.reject && s.rating === n ? "on" : "", n === 0 ? "0" : "★".repeat(n));
      b.title = n + " כוכבים";
      b.addEventListener("click", () => override({ id: s.id, rating: n, reject: 0 }));
      rate.append(b);
    }
    $("#lbReject").classList.toggle("on", !!s.reject);
    $("#lbReject").textContent = s.reject ? "בטל סינון (X)" : "סמן לסינון (X)";
    const reasons = $("#lbReasons"); reasons.replaceChildren();
    s.reasons.forEach(r => reasons.append(el("span", "reason", r)));
    s.tags.forEach(t => reasons.append(el("span", "reason tag", state.topicLabels[t] || t)));
    if (s.error) reasons.append(el("span", "reason", s.error));
    renderBurst(s);
  }

  async function renderBurst(s) {
    const box = $("#lbBurst"); box.replaceChildren();
    if (!s.burst) return;
    const members = await api("/api/burst/" + s.burst);
    if (!state.lb || state.lb.shot.id !== s.id) return;
    const kept = members.filter(m => m.burst_best).length;
    box.append(el("h4", null, `רצף של ${members.length} תמונות · ${kept === 1 ? "הממוסגרת בזהב נבחרה" : `${kept} הממוסגרות בזהב נבחרו`}`));
    const strip = el("div", "burst-strip");
    for (const m of members) {
      const f = el("figure", (m.burst_best ? "best " : "") + (m.id === s.id ? "current" : ""));
      const im = el("img"); im.src = m.thumb; im.loading = "lazy"; im.alt = m.name;
      f.append(im, el("figcaption", null, m.score != null ? Math.round(m.score * 100) + "" : ""));
      f.addEventListener("click", () => openLb(-1, m));
      strip.append(f);
    }
    box.append(strip);
    const toggle = async keep => {
      await override({ id: s.id, keep });
      const fresh = await api("/api/burst/" + s.burst);
      fresh.forEach(refreshCard);
    };
    if (!s.burst_best) {
      const b = el("button", "make-best", "הוסף לנבחרות ברצף (K)");
      b.addEventListener("click", () => toggle(true));
      box.append(b);
    } else if (kept > 1) {
      const b = el("button", "make-best", "הוצא מהנבחרות ברצף (K)");
      b.addEventListener("click", () => toggle(false));
      box.append(b);
    }
  }

  async function override(body) {
    const s = await api("/api/override", body);
    if (s.error) { alert(s.error); return; }
    refreshCard(s);
    if (state.lb && state.lb.shot.id === s.id) openLb(state.lb.index, s);
    clearTimeout(state.sumT);
    state.sumT = setTimeout(async () => { const sm = await loadSummary(); for (const k in tileEls) { const t = tileEls[k]; const st = sm.status || {}; if (st[k] !== undefined) t.target = st[k]; } setTileCounts(1); renderChips(); }, 400);
  }

  function closeLb() { lb.hidden = true; document.body.style.overflow = ""; state.lb = null; }
  function step(d) {
    if (!state.lb) return;
    let i = state.lb.index + d;
    if (i < 0) return;
    if (i >= state.items.length) {
      if (state.items.length < state.total) { loadShots(false).then(() => openLb(i)); }
      return;
    }
    openLb(i);
  }

  $("#lbClose").addEventListener("click", closeLb);
  $("#lbPrev").addEventListener("click", () => step(-1));
  $("#lbNext").addEventListener("click", () => step(1));
  $("#lbReject").addEventListener("click", () => { const s = state.lb.shot; override({ id: s.id, reject: s.reject ? 0 : 1 }); });
  $("#lbReset").addEventListener("click", () => override({ id: state.lb.shot.id, rating: null, reject: null }));
  document.addEventListener("keydown", e => {
    if (lb.hidden) return;
    const s = state.lb && state.lb.shot;
    if (e.key === "Escape") closeLb();
    else if (e.key === "ArrowLeft") step(1);    // RTL: left = next
    else if (e.key === "ArrowRight") step(-1);
    else if (/^[0-5]$/.test(e.key) && s) override({ id: s.id, rating: +e.key, reject: 0 });
    else if ((e.key === "x" || e.key === "X" || e.key === "ס") && s) override({ id: s.id, reject: s.reject ? 0 : 1 });
    else if ((e.key === "u" || e.key === "U" || e.key === "ו") && s) override({ id: s.id, rating: null, reject: null });
    else if ((e.key === "k" || e.key === "K" || e.key === "ל") && s && s.burst) {
      $("#lbBurst .make-best")?.click();
    }
  });

  $("#more").addEventListener("click", () => loadShots(false));
  $("#sortSel").addEventListener("change", e => { state.sort = e.target.value; loadShots(true); });
  $("#sortBtn").addEventListener("click", startSort);
  addEventListener("resize", sizeCanvas);

  /* ---------------- boot ---------------- */
  (async () => {
    const s = await loadSummary();
    renderTiles(s);
    sizeCanvas();
    await loadSample();
    if (reduceMotion) finishSort(); else requestAnimationFrame(frame);
    loadShots(true);
  })();
})();
