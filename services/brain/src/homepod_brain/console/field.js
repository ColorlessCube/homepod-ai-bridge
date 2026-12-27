// 点阵大字：字由点组成，点的大小就是轻重（0 到 1）。整个界面只有这一处用它，其余都是普通文字。
const MAX = 32; // 一次最多几块字，和着色器里的数组一样长
const VS = '#version 300 es\nin vec2 p;void main(){gl_Position=vec4(p,0,1);}';
const FS = `#version 300 es
precision highp float;
uniform sampler2D A,B,E;uniform vec2 size,m;uniform float dpr,cell,front,span,loud,t,split,mid,dark;
uniform vec4 ra[${MAX}],rb[${MAX}];uniform float wa[${MAX}],wb[${MAX}];
uniform vec3 ink,paper;out vec4 o;
float weigh(vec2 c,vec4 r[${MAX}],float w[${MAX}]){
  for(int i=0;i<${MAX};i++){if(r[i].z<=0.)break;if(c.x>=r[i].x&&c.x<r[i].z&&c.y>=r[i].y&&c.y<r[i].w)return w[i];}
  return 0.;
}
void main(){
  vec2 px=vec2(gl_FragCoord.x,size.y*dpr-gl_FragCoord.y)/dpr;
  vec2 c=(floor(px/cell)+.5)*cell,uv=c/size;
  float lod=log2(cell);
  float done=smoothstep(.04*span,.24*span,front-c.x),old=1.-smoothstep(-.03*span,.06*span,front-c.x);
  float r=0.;vec2 range=mix(vec2(.25,.6),vec2(.27,.56),dark); // 亮点在暗底上显得更大：重的收小，底纹压暗，轻的字才分得出来
  if(old>0.)r+=textureLod(A,uv,lod).r*mix(range.x,range.y,weigh(c,ra,wa))*old;
  if(done>0.)r+=textureLod(B,uv,lod).r*mix(range.x,range.y,weigh(c,rb,wb))*done;
  if(loud>0.){
    float e=texture(E,vec2(c.x/size.x,.5)).r*loud,h=e*size.y*.36;
    float wave=(1.-smoothstep(h-30.,h+6.,abs(c.y-mid)))*step(.03,e);
    float band=smoothstep(-.02*span,.04*span,front-c.x)*(1.-smoothstep(.09*span,.27*span,front-c.x));
    r=max(r,wave*band*(.36+.16*sin(c.x*.05+t*6.)));
  }
  float fade=smoothstep(0.,size.y*.22,c.y)*smoothstep(size.y,size.y*.78,c.y);
  float base=mix(.085,.058,dark)+.12*exp(-dot(c-m,c-m)/8000.);
  if(split>=0.)base=mix(base*.8,base+.15,step(split,c.x));
  r=max(r,base*fade);
  float d=length(px-c)/cell,aa=.5/(cell*dpr)*1.9;
  o=vec4(mix(paper,ink,(1.-smoothstep(r-aa,r+aa,d))*smoothstep(.02,.08,r)),1.);
}`;

const pen = document.createElement('canvas').getContext('2d');
const FONT = (px) => `600 ${px}px "PingFang SC","Noto Sans SC",sans-serif`;
const isWide = (ch) => /[^\x00-\x7f]/.test(ch);

/** 把几段字排进给定的宽高：先求能放下的最大字号，太小才多排一行。 */
function arrange(words, W, H, { gap, max, pad }) {
  const noted = words.some((w) => w.note), leading = (lines) => (noted && (gap || lines > 1) ? 1.78 : gap ? 1.42 : 1.22); // 有说明时给它留出一行
  pen.font = FONT(100);
  const units = words.flatMap((w, i) => {
    const whole = [...w.t].length <= 5 || !isWide(w.t) || gap;
    return (whole ? [w.t] : [...w.t]).map((t, k) => ({ t, i, w: pen.measureText(t).width / 100, gap: k ? 0 : gap }));
  });
  const pack = (limit) => { // 按宽度逐行往下放
    const lines = [[]]; let x = 0;
    for (const u of units) {
      const add = (lines.at(-1).length ? u.gap : 0) + u.w;
      if (lines.at(-1).length && x + add > limit) { lines.push([]); x = 0; }
      x += (lines.at(-1).length ? u.gap : 0) + u.w; lines.at(-1).push(u);
    }
    return lines;
  };
  const wide = (lines) => Math.max(...lines.map((l) => l.reduce((s, u, k) => s + u.w + (k ? u.gap : 0), 0)));
  const inner = W - pad * 2, enough = W > 760 ? 92 : 58;
  let best = null;
  for (let n = 1; n <= 5; n++) {
    let lo = Math.max(...units.map((u) => u.w)), hi = wide([units]);
    for (let k = 0; k < 18; k++) { const m = (lo + hi) / 2; if (pack(m).length <= n) hi = m; else lo = m; }
    const lines = pack(hi + 1e-6), size = Math.min(max, inner / wide(lines), (H * 0.84) / (lines.length * leading(lines.length)));
    if (!best || size > best.size * 1.05) best = { lines, size };
    if (size >= enough) break;
  }
  const { lines, size } = best, lead = size * leading(lines.length), top = H / 2 - ((lines.length - 1) * lead) / 2 - (noted && lines.length > 1 ? size * 0.16 : 0);
  const glyphs = [], rects = [];
  lines.forEach((line, l) => {
    let x = pad;
    const y = top + l * lead;
    line.forEach((u, k) => {
      if (k) x += u.gap * size;
      const last = rects.at(-1);
      glyphs.push([u.t, x, y]);
      if (last && last.i === u.i && last.line === l) last.x1 = x + u.w * size;
      else rects.push({ i: u.i, line: l, x0: x, x1: x + u.w * size, y0: y - size * 0.62, y1: y + size * 0.62 });
      x += u.w * size;
    });
  });
  return { glyphs, rects, size };
}

export function createField(host, { onPick }) {
  const cv = document.createElement('canvas'), over = document.createElement('div');
  over.className = 'over';
  host.append(cv, over);
  const gl = cv.getContext('webgl2', { antialias: false, preserveDrawingBuffer: true });
  const pr = gl.createProgram();
  for (const [type, src] of [[gl.VERTEX_SHADER, VS], [gl.FRAGMENT_SHADER, FS]]) {
    const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s);
    if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s));
    gl.attachShader(pr, s);
  }
  gl.linkProgram(pr); gl.useProgram(pr);
  gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
  const loc = gl.getAttribLocation(pr, 'p'); gl.enableVertexAttribArray(loc); gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
  const where = {}, u = (n) => (where[n] ??= gl.getUniformLocation(pr, n));
  const tex = ['A', 'B', 'E'].map((n, i) => {
    const t = gl.createTexture(); gl.activeTexture(gl.TEXTURE0 + i); gl.bindTexture(gl.TEXTURE_2D, t); gl.uniform1i(u(n), i);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE); gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, i < 2 ? gl.LINEAR_MIPMAP_LINEAR : gl.LINEAR);
    return t;
  });
  const bind = (unit, t) => { gl.activeTexture(gl.TEXTURE0 + unit); gl.bindTexture(gl.TEXTURE_2D, t); };

  const calm = matchMedia('(prefers-reduced-motion: reduce)');
  let W = 0, H = 0, now = null, was = null, front = 1e5, loud = 0, clock = 0, mouse = [-999, -999], split = -1, splitTo = -1, raf = 0, last = 0, sweep = null, ink, paper;

  function paint(scene) { // 只画一张字的底稿，每块字各自的轻重在着色器里乘
    const c = document.createElement('canvas'); c.width = W; c.height = H;
    const g = c.getContext('2d'); g.fillStyle = '#000'; g.fillRect(0, 0, W, H);
    g.fillStyle = '#fff'; g.textBaseline = 'middle'; g.font = FONT(scene.size);
    for (const [t, x, y] of scene.glyphs) g.fillText(t, x, y);
    bind(1, tex[1]); gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, c); gl.generateMipmap(gl.TEXTURE_2D);
  }
  function send(name, scene) {
    const r = new Float32Array(MAX * 4), w = new Float32Array(MAX);
    scene?.rects.slice(0, MAX).forEach((q, k) => { r.set([q.x0, q.y0, q.x1, q.y1], k * 4); w[k] = scene.w[q.i]; });
    gl.uniform4fv(u(`r${name}`), r); gl.uniform1fv(u(`w${name}`), w);
  }
  function draw() {
    const dpr = cv.width / W; // 字小的时候点也要细，不然笔画会糊在一起
    gl.uniform2f(u('size'), W, H); gl.uniform2f(u('m'), ...mouse);
    for (const [k, v] of Object.entries({ dpr, cell: (dpr >= 2 ? 3 : 4) - (now && now.size < 84 ? 1 : 0), front, span: W, loud, t: clock, split, mid: H / 2, dark: ink[0] > paper[0] ? 1 : 0 })) gl.uniform1f(u(k), v);
    gl.uniform3f(u('ink'), ...ink); gl.uniform3f(u('paper'), ...paper);
    send('a', was); send('b', now);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
  }
  function frame(t) {
    const dt = Math.min(0.05, (t - (last || t - 16)) / 1000); last = t; clock += dt;
    let busy = false;
    if (now) now.w = now.w.map((v, i) => { const d = now.to[i] - v; if (Math.abs(d) < 0.004) return now.to[i]; busy = true; return v + d * (1 - Math.exp(-dt * 11)); });
    if (split !== splitTo) { busy = true; split = split < 0 || splitTo < 0 || Math.abs(splitTo - split) < 0.5 ? splitTo : split + (splitTo - split) * (1 - Math.exp(-dt * 20)); }
    if (sweep) {
      const k = Math.min(1, (t - sweep.at) / sweep.ms);
      front = W * (-0.04 + 1.34 * k); busy = true;
      if (k === 1) settle();
    }
    draw();
    if (busy) raf = requestAnimationFrame(frame); else { raf = 0; last = 0; }
  }
  function settle() { const end = sweep?.end; sweep = null; front = 1e5; loud = 0; host.classList.remove('sweeping'); end?.(); }
  const wake = () => { if (!raf) raf = requestAnimationFrame(frame); };

  function overlay() { // 说明和可以按的字用普通元素盖在点阵上，键盘和读屏软件都能用
    over.replaceChildren(...now.words.flatMap((w, i) => {
      const mine = now.rects.filter((r) => r.i === i), r = mine.at(-1);
      if (!r) return [];
      const out = [];
      if (w.id !== undefined) {
        const b = document.createElement('button');
        b.style.cssText = `left:${r.x0}px;top:${r.y0}px;width:${r.x1 - r.x0}px;height:${r.y1 - r.y0}px`;
        b.setAttribute('aria-label', [w.t, w.note].filter(Boolean).join('，'));
        b.setAttribute('aria-pressed', w.w > 0.5); b.dataset.id = w.id;
        if (w.off) b.setAttribute('aria-disabled', 'true');
        onPick(b, w);
        out.push(b);
      }
      if (w.note) {
        const n = document.createElement('span');
        n.className = `note${w.w > 0.5 ? '' : ' faint'}`; n.textContent = w.note; n.ariaHidden = w.id !== undefined;
        n.style.cssText = `left:${Math.min(W - 24, now.gap ? r.x0 : (r.x0 + r.x1) / 2)}px;top:${r.y1 + 2}px`;
        if (!now.gap) n.classList.add('mid');
        out.push(n);
      }
      return out;
    }));
  }

  function build(words, { gap = 0, max = 172 } = {}) {
    const pad = Math.max(20, Math.min(64, W * 0.0445));
    return { words, gap, max, ...arrange(words, W, H, { gap, max: W > 760 ? max : 110, pad }), w: words.map((x) => x.w), to: words.map((x) => x.w) };
  }
  function readColors() { // 颜色只写在样式里，深浅色切换后从那里重新取
    const s = getComputedStyle(host), rgb = (v) => v.match(/[\d.]+/g).slice(0, 3).map((n) => n / 255);
    ink = rgb(s.color); paper = rgb(s.backgroundColor);
  }
  readColors();
  const api = {
    recolor() { readColors(); if (W) draw(); },
    /** 换一组字。voice 是音量起伏（0 到 1 的数组），有它就先画声音再聚成字。 */
    show(words, opt = {}) {
      api.args = [words, opt];
      if (!W) return Promise.resolve();
      settle(); // 上一次换字还没放完时，直接到结尾
      const same = now && !opt.voice && now.words.map((x) => x.t).join('|') === words.map((x) => x.t).join('|');
      splitTo = opt.split === undefined ? -1 : opt.split * W;
      if (same) { now.to = words.map((x) => x.w); now.words = words; overlay(); wake(); return Promise.resolve(); }
      const before = now;
      now = build(words, opt);
      if (opt.live && before) now.w = now.w.map((v, i) => before.w[i] ?? 0);
      else { was = before; [tex[0], tex[1]] = [tex[1], tex[0]]; bind(0, tex[0]); }
      paint(now); overlay();
      if (calm.matches || opt.live || !before) { front = 1e5; wake(); return Promise.resolve(); }
      loud = 0;
      if (opt.voice) {
        const row = new Uint8Array(1024); opt.voice.forEach((v, i) => { row[i * 4] = v * 255; });
        bind(2, tex[2]); gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, 256, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, row); loud = 1;
      }
      host.classList.add('sweeping');
      return new Promise((end) => { sweep = { at: performance.now(), ms: opt.ms ?? (opt.voice ? 1800 : 620), end }; front = -0.04 * W; wake(); });
    },
    /** 只改轻重，不换字：按住喂食时用。 */
    weigh(i, v) { if (now) { now.to[i] = v; now.w[i] = v; wake(); } },
    split(v) { splitTo = v * W; split = splitTo; wake(); },
    get done() { return !sweep; },
  };
  new ResizeObserver(() => {
    const r = host.getBoundingClientRect(), dpr = Math.min(2, Math.max(1, Math.round(devicePixelRatio)));
    if (Math.round(r.width) === W && Math.round(r.height) === H) return;
    W = Math.round(r.width); H = Math.round(r.height); cv.width = W * dpr; cv.height = H * dpr; gl.viewport(0, 0, cv.width, cv.height);
    now = was = null; settle();
    if (api.args) api.show(api.args[0], { ...api.args[1], voice: undefined });
  }).observe(host);
  host.addEventListener('pointermove', (e) => { const r = host.getBoundingClientRect(); mouse = [e.clientX - r.left, e.clientY - r.top]; wake(); });
  host.addEventListener('pointerleave', () => { mouse = [-999, -999]; wake(); });
  return api;
}
