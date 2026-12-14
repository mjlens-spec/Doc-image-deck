#!/usr/bin/env python3
"""ChatGPT 网页版生图后端：在 ego lite（ego-browser）的 agent space 里打开 chatgpt.com/images，
用已登录的 ChatGPT 账号出图，按对话 ID 取回原图。imagegen.py 的 --backend web 调用本模块。

流程：
  1. 提交（持文件锁，多个进程排队）：确保页面在 /images 且已登录 → 清空输入框 → 记下当前对话列表 →
     上传参考图并等上传完成 → 输入提示词 → 回车 → 确认输入框已清空。
  2. 等图（不持锁，可并行）：轮询对话列表，找到提交后新出现、且用户消息与本次提示词一致的对话；
     等其中的生图结果状态为 final，再通过页面自己的下载接口取原图 PNG。
  3. 没有其他生图任务在跑时关闭 TaskSpace（环境变量 CHATGPT_WEB_KEEP_OPEN=1 时保留，由调用方最后 close）。

登录令牌只在页面内使用，不离开浏览器。界面上的操作同一时间只有一个进程在做，生成本身可以并行。

退出码约定（由 imagegen.py 转成进程退出码）：1 参数或环境问题 | 2 未生成（拒绝、限额、页面报错）|
3 需要用户处理（ChatGPT 未登录、space 被用户接管）| 124 超时。
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time
import uuid

SITE = "https://chatgpt.com/images"


class WebGenError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code
        self.msg = msg


def find_ego():
    p = shutil.which("ego-browser")
    if p:
        return p
    for cand in (pathlib.Path.home() / ".local" / "bin" / "ego-browser",
                 pathlib.Path(os.environ.get("LOCALAPPDATA", "")) / "ego" / "bin" / "ego-browser.exe"):
        if str(cand) not in (".", "") and cand.is_file():
            return str(cand)
    return None


def state_dir():
    base = os.environ.get("LOCALAPPDATA") if os.name == "nt" else os.path.join(pathlib.Path.home(), ".cache")
    d = pathlib.Path(base or pathlib.Path.home()) / "chatgpt-web-imagegen"
    (d / "jobs").mkdir(parents=True, exist_ok=True)
    return d


def space_name():
    return os.environ.get("CHATGPT_WEB_SPACE") or time.strftime("ChatGPT 生图 %m%d")


class FileLock:
    """跨进程互斥。macOS / Linux 用 fcntl，Windows 用 msvcrt。"""

    def __init__(self, path):
        self.path = str(path)
        self.fh = None

    def __enter__(self):
        self.fh = open(self.path, "a+")
        if os.name == "nt":
            import msvcrt
            while True:
                try:
                    self.fh.seek(0)
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.5)
        else:
            import fcntl
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        finally:
            self.fh.close()


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _registry(update=None):
    """读写正在运行的生图进程表与已认领的对话 ID；调用方须持有 state.lock。"""
    p = state_dir() / "state.json"
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    st.setdefault("active", {})
    st.setdefault("claimed", [])
    st["active"] = {k: v for k, v in st["active"].items() if _pid_alive(int(k))}
    if update:
        update(st)
    st["claimed"] = st["claimed"][-200:]
    p.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    return st


# ---------------------------------------------------------------- ego-browser 脚本

JS_COMMON = r"""
const fs = await import("node:fs/promises");
const J = JSON.parse(await fs.readFile(__JOB__, "utf8"));
const BOX = "css=div[role='textbox'][contenteditable='true']";
const PHOTO_INPUT = "css=input[type='file'][multiple][accept='image/*']";
function done(o) { console.log("@@RESULT@@" + JSON.stringify(o)); }
const norm = (s) => String(s || "").replace(/\s+/g, "");

async function openSpace() {
  const entry = (await listTaskSpaces()).find((s) => s.name === J.space);
  let task;
  if (!entry) task = await taskSpace(J.space);
  else if (entry.ownership === "agentDelegatedToUser") task = await takeOverTaskSpace(entry.id);
  else if (entry.ownership === "agent") task = await taskSpace(entry.id);
  else return { err: "space「" + J.space + "」归用户所有，脚本不接管；请在 ego lite 里关闭它，或设置 CHATGPT_WEB_SPACE 换一个名字" };
  let page = (await task.pages())[0];
  if (!page) {
    const tab = (await task.tabs()).find((t) => t.openedBy !== "unknown");
    page = tab ? await task.adopt(tab.page) : await task.newPage();
  }
  return { task, page };
}

// 页面内调用 ChatGPT 自己的接口；登录令牌只在页面里使用
async function api(page, path) {
  for (let i = 0; i < 3; i++) {
    try {
      return await page.evaluate(async (p) => {
        const now = Date.now();
        if (!window.__cgTok || now - window.__cgTokAt > 240000) {
          const s = await (await fetch("/api/auth/session", { credentials: "include" })).json();
          if (!s || !s.accessToken) return { __err: "login" };
          window.__cgTok = s.accessToken; window.__cgTokAt = now;
        }
        const r = await fetch(p, { headers: { Authorization: "Bearer " + window.__cgTok } });
        if (r.status === 401) { window.__cgTok = null; return { __err: "login" }; }
        if (!r.ok) return { __err: "http " + r.status };
        return await r.json();
      }, path);
    } catch (e) {
      if (i === 2) return { __err: "evaluate: " + e.message };
      await new Promise((r) => setTimeout(r, 1500));
    }
  }
}

async function convSummary(page, cid) {
  const c = await api(page, `/backend-api/conversations/${cid}?num_turns=10`);
  if (!c || c.__err) return { err: c && c.__err };
  const msgs = c.messages || [];
  const user = msgs.find((m) => m.author && m.author.role === "user");
  const userText = user ? (user.content.parts || []).filter((p) => typeof p === "string").join("\n") : "";
  const images = [];
  const texts = [];
  let model = null;
  for (const m of msgs) {
    const role = m.author && m.author.role;
    const md = m.metadata || {};
    if (md.model_slug) model = md.model_slug;
    if (role === "tool" && m.content && m.content.content_type === "multimodal_text") {
      for (const p of m.content.parts || []) {
        if (p && p.content_type === "image_asset_pointer" && p.asset_pointer) {
          images.push({
            fileId: String(p.asset_pointer).split("://").pop(),
            status: (md.ghostrider && md.ghostrider.status) || m.status || "",
            w: p.width, h: p.height,
          });
        }
      }
    }
    if (role === "assistant" && m.content && m.content.content_type === "text") {
      const t = (m.content.parts || []).filter((p) => typeof p === "string").join("").trim();
      if (t) texts.push(t);
    }
  }
  return { userText, images, texts, model, defaultModel: c.default_model_slug };
}

// 在「图像」页的模型选择器里选中版本号最高的模型（不选标了「下线」的），返回选中的型号和思考强度
async function ensureNewestModel(page) {
  const PICKER = "css=form button[aria-label*='模型']";
  const read = () => page.evaluate(() => {
    const radios = [...document.querySelectorAll("[role=menuitemradio]")].map((e) => ({
      text: e.innerText.replace(/\s+/g, " ").trim(), checked: e.getAttribute("aria-checked") === "true",
    }));
    const sl = document.querySelector("[role=menu] [role=slider], [role=slider]");
    const label = sl ? (sl.getAttribute("aria-valuetext") || "") : "";
    const menu = document.querySelector("[role=menu]");
    return { radios, strength: label || (menu ? menu.innerText.split("\n")[0] : ""), locked: menu ? /已锁定|locked/i.test(menu.innerText) : false };
  });
  try {
    await page.click(PICKER, { label: "open model picker" });
    await page.waitForTimeout(700);
    let s = await read();
    // 版本号逐段按整数比较（6.10 高于 6.2）
    const ver = (t) => { const m = t.match(/GPT-(\d+(?:\.\d+)*)/i); return m ? m[1].split(".").map(Number) : null; };
    const cmp = (a, b) => { for (let i = 0; i < Math.max(a.length, b.length); i++) { const d = (a[i] || 0) - (b[i] || 0); if (d) return d; } return 0; };
    const cands = s.radios.filter((r) => ver(r.text) && !/下线|retir/i.test(r.text));
    cands.sort((a, b) => cmp(ver(b.text), ver(a.text)));
    const best = cands[0];
    let picked = (s.radios.find((r) => r.checked) || {}).text || "";
    if (best && !best.checked) {
      const name = best.text.split(" ")[0];
      try { await page.click(`loc=role:menuitem[name='选择模型']`, { label: "open model submenu" }); await page.waitForTimeout(400); } catch (e) {}
      await page.click(`loc=role:menuitemradio[name*='${name}']`, { label: "select newest model" });
      await page.waitForTimeout(600);
      const again = await read();
      if (!again.radios.length) { await page.click(PICKER, { label: "reopen model picker" }); await page.waitForTimeout(600); }
      s = await read();
      picked = (s.radios.find((r) => r.checked) || {}).text || name;
    }
    await page.keyboard.press("Escape");
    await page.waitForTimeout(300);
    return { model: picked, newest: best ? best.text : "", strength: s.strength, topLocked: s.locked };
  } catch (e) {
    try { await page.keyboard.press("Escape"); } catch (e2) {}
    return { model: "", error: String(e.message || e).slice(0, 200) };
  }
}

async function ensureImagesPage(task, page) {
  if (!/^https:\/\/chatgpt\.com\/images/.test(await page.url())) {
    await page.goto(J.site, { timeout: 60000 });
  }
  for (let i = 0; i < 40; i++) {
    const url = await page.url();
    if (/\/auth\/|login/.test(url)) return "login";
    const ready = await page.evaluate(() => !!document.querySelector("div[role=textbox][contenteditable=true]"));
    if (ready) {
      const s = await api(page, "/backend-api/me");
      return s && s.__err === "login" ? "login" : "ok";
    }
    await page.waitForTimeout(1000);
  }
  return "noui";
}
"""

JS_SUBMIT = r"""
const o = await openSpace();
if (o.err) { done({ code: 3, msg: o.err }); }
else {
  const { task, page } = o;
  console.error(`ChatGPT 网页生图：TaskSpace「${J.space}」（spaceId ${task.spaceId}）`);
  const st = await ensureImagesPage(task, page);
  if (st === "login") {
    await task.handOff();
    done({ code: 3, msg: `ego lite 里的 ChatGPT 未登录：已把 TaskSpace「${J.space}」（spaceId ${task.spaceId}）交给用户，请在 ego 窗口登录 chatgpt.com 后重试` });
  } else if (st !== "ok") {
    done({ code: 2, msg: "chatgpt.com/images 没有出现输入框，页面可能改版或加载失败" });
  } else {
    await page.keyboard.press("Escape");
    const picked = J.pickModel ? await ensureNewestModel(page) : { model: "" };
    if (J.pickModel && (!picked.model || (picked.newest && picked.model !== picked.newest))) {
      console.error("ChatGPT 网页生图：没能确认模型选择，" + JSON.stringify(picked));
    }
    // 清掉上一次残留的附件和文字
    await page.evaluate(() => [...document.querySelectorAll("form button")]
      .filter((b) => /^(移除|Remove)/.test(b.getAttribute("aria-label") || "")).forEach((b) => b.click()));
    await page.click(BOX, { label: "focus image prompt" });
    await page.keyboard.press("ControlOrMeta+A");
    await page.keyboard.press("Backspace");
    const list = await api(page, "/backend-api/conversations?offset=0&limit=30&order=updated");
    const before = (list && list.items ? list.items : []).map((i) => i.id);
    let uploaded = true;
    if (J.refs.length) {
      await page.setInputFiles(PHOTO_INPUT, J.refs);
      uploaded = false;
      let calm = 0;
      for (let i = 0; i < 120 && !uploaded; i++) {
        await page.waitForTimeout(500);
        const s = await page.evaluate(() => {
          const box = document.querySelector("div[role=textbox][contenteditable=true]");
          const form = box && box.closest("form");
          if (!form) return { n: 0, busy: 1 };
          return {
            n: [...form.querySelectorAll("button")].filter((b) => /^(移除|Remove)/.test(b.getAttribute("aria-label") || "")).length,
            busy: form.querySelectorAll("[role=progressbar], svg circle, [aria-busy=true]").length,
          };
        });
        calm = s.n >= J.refs.length && s.busy === 0 ? calm + 1 : 0;
        if (calm >= 3 && i >= 3) uploaded = true;
      }
    }
    if (!uploaded) {
      done({ code: 2, msg: "参考图 60 秒内没有上传完成" });
    } else {
      await page.click(BOX, { label: "focus image prompt" });
      await page.keyboard.insertText(J.text);
      await page.waitForTimeout(400);
      await page.keyboard.press("Enter");
      let sent = false;
      let alert = "";
      for (let i = 0; i < 60 && !sent; i++) {
        await page.waitForTimeout(500);
        const s = await page.evaluate(() => {
          const box = document.querySelector("div[role=textbox][contenteditable=true]");
          const al = [...document.querySelectorAll("[role=alert], [data-testid*=toast], [class*=toast]")]
            .map((e) => e.innerText.trim()).filter(Boolean).join(" | ");
          return { empty: !box || !box.innerText.trim(), alert: al };
        });
        sent = s.empty;
        alert = s.alert || alert;
      }
      if (!sent) done({ code: 2, msg: "提示词没有发出去" + (alert ? "：" + alert : "（输入框未清空）") });
      else done({ code: 0, before, spaceId: task.spaceId, picked });
    }
  }
}
"""

JS_WAIT = r"""
const o = await openSpace();
if (o.err) { done({ code: 3, msg: o.err }); }
else {
  const { task, page } = o;
  const deadline = Date.now() + J.timeout * 1000;
  const before = new Set(J.before);
  let cid = null, firstText = 0, result = null, model = null;
  while (!result && Date.now() < deadline) {
    if (!cid) {
      let claimed = [];
      try { claimed = JSON.parse(await fs.readFile(J.state, "utf8")).claimed || []; } catch (e) {}
      const list = await api(page, "/backend-api/conversations?offset=0&limit=30&order=updated");
      if (list && list.__err === "login") { result = { code: 3, msg: "ChatGPT 登录已失效，请在 ego 窗口重新登录" }; break; }
      const fresh = (list && list.items ? list.items : [])
        .filter((it) => !before.has(it.id) && !claimed.includes(it.id))
        .sort((a, b) => String(a.create_time).localeCompare(String(b.create_time)));
      for (const it of fresh) {
        const s = await convSummary(page, it.id);
        if (s.err) continue;
        const a = norm(s.userText), b = norm(J.text);
        if (a === b || (b.length > 400 && a.slice(0, 400) === b.slice(0, 400))) { cid = it.id; break; }
      }
    }
    if (cid) {
      const s = await convSummary(page, cid);
      if (!s.err) {
        model = s.model || model;
        const finals = s.images.filter((x) => x.status === "final" || x.status === "finished_successfully");
        if (finals.length) {
          const files = [];
          for (const [k, im] of finals.entries()) {
            const d = await api(page, `/backend-api/files/download/${im.fileId}?conversation_id=${cid}&inline=false`);
            if (!d || !d.download_url) { result = { code: 2, msg: "取不到下载地址：" + JSON.stringify(d).slice(0, 200), cid }; break; }
            const path = `${J.tmpdir}/${J.id}_${k + 1}`;
            const r = await page.fetch(d.download_url, { saveAs: path, timeout: 120000 });
            if (!r.ok) { result = { code: 2, msg: "下载失败 HTTP " + r.status, cid }; break; }
            files.push({ path, mime: d.mime_type || "", w: im.w, h: im.h });
          }
          if (!result) result = { code: 0, cid, files, model, defaultModel: s.defaultModel };
          break;
        }
        if (s.texts.length && !s.images.length) {
          if (!firstText) firstText = Date.now();
          if (Date.now() - firstText > 20000) { result = { code: 2, msg: "ChatGPT 没有出图，回复：" + s.texts.join(" ").slice(0, 500), cid }; break; }
        }
      }
    }
    await page.waitForTimeout(4000);
  }
  done(result || { code: 124, msg: `${J.timeout} 秒内没有拿到图` + (cid ? `（对话 ${cid}）` : "（没找到对应的对话）"), cid });
}
"""

JS_CLOSE = r"""
const entry = (await listTaskSpaces()).find((s) => s.name === J.space);
if (entry && entry.ownership === "agent") {
  const task = await taskSpace(entry.id);
  await task.finish({ keep: [] });
  done({ code: 0, closed: entry.id });
} else done({ code: 0, closed: null, ownership: entry ? entry.ownership : null });
"""


def _run_js(ego, body, job, timeout):
    jobs = state_dir() / "jobs"
    jp = jobs / f"{job['id']}_{int(time.time() * 1000)}.json"
    jp.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
    script = JS_COMMON.replace("__JOB__", json.dumps(str(jp))) + body
    try:
        proc = subprocess.run([ego, "nodejs"], input=script, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        raise WebGenError(124, f"ego-browser 脚本 {timeout} 秒未结束")
    finally:
        try:
            jp.unlink()
        except OSError:
            pass
    # 不接终端时 ego-browser 把 console.log 和 console.error 都写到 stderr（后者带 [error] 前缀），两路都要读
    lines = [ln[len("[error] "):] if ln.startswith("[error] ") else ln
             for ln in ((proc.stdout or "") + "\n" + (proc.stderr or "")).splitlines()]
    for line in lines:
        if line.startswith("ChatGPT 网页生图"):
            print("imagegen: " + line, file=sys.stderr)
    for line in reversed(lines):
        if line.startswith("@@RESULT@@"):
            return json.loads(line[len("@@RESULT@@"):])
    tail = "\n".join(((proc.stdout or "") + "\n" + (proc.stderr or "")).strip().splitlines()[-15:])
    raise WebGenError(1, f"ego-browser 脚本没有返回结果（退出码 {proc.returncode}）：\n{tail}")


def close_space(ego=None):
    ego = ego or find_ego()
    if not ego:
        return None
    job = {"id": "close", "space": space_name(), "site": SITE}
    return _run_js(ego, JS_CLOSE, job, 120)


def close_if_idle():
    """没有生图进程在跑时关闭 TaskSpace；批量生成结束后调用。"""
    sd = state_dir()
    with FileLock(sd / "state.lock"):
        st = _registry()
        if st["active"]:
            return {"code": 0, "closed": None, "busy": len(st["active"])}
        return close_space()


def build_text(prompt, size):
    head = f"Aspect ratio: {size}.\n\n" if size else ""
    return head + prompt.strip()


def _is_png(path):
    with open(path, "rb") as f:
        return f.read(8) == b"\x89PNG\r\n\x1a\n"


def _to_png(src, dst):
    if _is_png(src):
        shutil.copyfile(src, dst)
        return
    try:
        from PIL import Image
        Image.open(src).save(dst, "PNG")
        return
    except ImportError:
        pass
    if sys.platform == "darwin":
        r = subprocess.run(["sips", "-s", "format", "png", src, "--out", dst], capture_output=True)
        if r.returncode == 0:
            return
    raise WebGenError(2, f"下载到的不是 PNG，且本机无法转换：{src}")


def generate(prompt, out, refs=(), size=None, timeout=600):
    """生成一张图（或一组）。返回保存好的临时 PNG 路径列表，由调用方复制到目标位置。"""
    ego = find_ego()
    if not ego:
        raise WebGenError(1, "未找到 ego-browser（ego lite）。安装 ego lite，或改用 --backend codex")
    sd = state_dir()
    tmpdir = sd / "tmp"
    tmpdir.mkdir(exist_ok=True)
    job_id = uuid.uuid4().hex[:12]
    job = {
        "id": job_id, "space": space_name(), "site": SITE, "text": build_text(prompt, size),
        "refs": [str(pathlib.Path(r).resolve()) for r in refs], "timeout": int(timeout),
        "tmpdir": str(tmpdir), "state": str(sd / "state.json"),
        # 每次提交前在模型选择器里选中版本号最高的模型；设 CHATGPT_WEB_PICK_MODEL=0 跳过
        "pickModel": os.environ.get("CHATGPT_WEB_PICK_MODEL") != "0",
    }
    me = str(os.getpid())
    with FileLock(sd / "state.lock"):
        _registry(lambda st: st["active"].__setitem__(me, time.time()))
    try:
        with FileLock(sd / "submit.lock"):
            sub = _run_js(ego, JS_SUBMIT, job, 300)
        if sub.get("code"):
            raise WebGenError(sub["code"], sub.get("msg", "提交失败"))
        pk = sub.get("picked") or {}
        if pk.get("model"):
            print(f"imagegen: 模型选择器：{pk['model']}，思考强度 {pk.get('strength', '?')}"
                  + ("（最高一档已锁定）" if pk.get("topLocked") else ""), file=sys.stderr)
            if pk.get("newest") and not pk["model"].startswith(pk["newest"].split(" ")[0]):
                print(f"imagegen: 警告：选择器里最新的是 {pk['newest']}，但当前选中的是 {pk['model']}", file=sys.stderr)
        elif job["pickModel"]:
            print("imagegen: 警告：没能读取或切换模型选择器，本张沿用页面当前的模型"
                  + (f"（{pk['error']}）" if pk.get("error") else ""), file=sys.stderr)
        job["before"] = sub.get("before", [])
        res = _run_js(ego, JS_WAIT, job, int(timeout) + 120)
        if res.get("code"):
            raise WebGenError(res["code"], res.get("msg", "未生成"))
        with FileLock(sd / "state.lock"):
            _registry(lambda st: st["claimed"].append(res["cid"]))
        if res.get("model"):
            print(f"imagegen: ChatGPT 网页版出图，对话 {res['cid']}，调度模型 {res['model']}", file=sys.stderr)
        pngs = []
        for f in res["files"]:
            dst = f["path"] + ".png"
            _to_png(f["path"], dst)
            if f["path"] != dst:
                try:
                    os.remove(f["path"])
                except OSError:
                    pass
            pngs.append(dst)
        return pngs
    finally:
        with FileLock(sd / "state.lock"):
            st = _registry(lambda st: st["active"].pop(me, None))
            if not st["active"] and os.environ.get("CHATGPT_WEB_KEEP_OPEN") != "1":
                try:
                    close_space(ego)
                except WebGenError as e:
                    print(f"imagegen: 关闭 TaskSpace 失败：{e.msg}", file=sys.stderr)


if __name__ == "__main__":
    # 单独运行：python3 chatgpt_web.py close  关闭生图用的 TaskSpace
    if sys.argv[1:] == ["close"]:
        print(json.dumps(close_if_idle(), ensure_ascii=False))
    else:
        print(__doc__)
