// 应用状态：数据来源、令牌、服务是否在线。页面通过 app.api 读写，401 统一回到解锁界面。
import { createDemo } from './api/demo.js';
import { createHttp } from './api/http.js';

const TOKEN = 'hp.token', MODE = 'hp.mode';
const bus = new EventTarget();
const session = { get: (k) => JSON.parse(sessionStorage.getItem(`hp.demo.${k}`) ?? 'null') ?? undefined, set: (k, v) => sessionStorage.setItem(`hp.demo.${k}`, JSON.stringify(v)) };

export const app = {
  mode: localStorage.getItem(MODE) ?? document.querySelector('meta[name=hp-default-mode]').content,
  health: null, online: null, healthAt: 0, unlocked: false, tokenNeeded: true,
  on(type, fn) { bus.addEventListener(type, fn); return () => bus.removeEventListener(type, fn); },
  emit(type, detail) { bus.dispatchEvent(new CustomEvent(type, { detail })); },
  get token() { return sessionStorage.getItem(TOKEN) ?? ''; },

  connect(mode = this.mode) {
    this.mode = mode;
    localStorage.setItem(MODE, mode);
    const getToken = () => this.token;
    this.raw = mode === 'demo' ? (this.demo ??= createDemo({ getToken, store: session })) : createHttp({ getToken });
    this.api = new Proxy(this.raw, {
      get: (t, k) => typeof t[k] !== 'function' ? t[k] : async (...a) => {
        try { return await t[k](...a); } catch (e) {
          if (e.status === 401 && this.unlocked) this.lock('令牌已失效，请重新输入。');
          throw e;
        }
      },
    });
    this.health = null; this.online = null;
  },

  async checkHealth() {
    const raw = this.raw;
    let health = null;
    try { health = await raw.health(); } catch { /* 离线由 online 表示 */ }
    if (raw !== this.raw) return;
    const was = this.online;
    this.online = !!health;
    if (health) { this.health = health; this.healthAt = Date.now(); }
    this.emit('health', { changed: was !== null && was !== this.online });
  },
  get uptime() { return this.health ? this.health.uptime_seconds + (Date.now() - this.healthAt) / 1000 : 0; },

  // 传入候选令牌验证；不传则用已保存的令牌，没有保存时等于检查服务端是否需要令牌
  async unlock(candidate) {
    const before = this.token;
    if (candidate !== undefined) sessionStorage.setItem(TOKEN, candidate);
    try {
      await this.raw.checkToken();
      this.tokenNeeded = !!this.token;
      this.unlocked = true;
      this.emit('unlock');
    } catch (e) {
      if (candidate !== undefined) before ? sessionStorage.setItem(TOKEN, before) : sessionStorage.removeItem(TOKEN);
      if (e.status === 401) sessionStorage.removeItem(TOKEN);
      throw e;
    }
  },
  lock(reason) {
    sessionStorage.removeItem(TOKEN);
    this.unlocked = false;
    this.emit('lock', reason);
  },
};
app.connect();
