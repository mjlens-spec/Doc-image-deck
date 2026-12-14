#!/usr/bin/env python3
"""生成或修改图片，使用 ChatGPT 订阅额度，不调用 API。两个后端：

  web    在 ego lite（ego-browser）里打开 ChatGPT 网页版 chatgpt.com/images 出图，用网页版当前的生图模型
         （实现见 chatgpt_web.py）。装了 ego-browser 时默认用它
  codex  通过 Codex CLI 内置 image_gen 出图。没有 ego-browser 时默认用它，也可用 --backend codex 指定

用法：
  imagegen.py "<提示词>" -o <输出.png> [--ref 图片 ...] [--size 16:9|1536x1024] [--backend auto|web|codex]
              [--effort low] [--timeout 600]
  imagegen.py --close                     关闭网页后端的 TaskSpace（批量生成结束后调用）

默认后端也可用环境变量 IMAGEGEN_BACKEND 指定。
成功时向 stdout 逐行输出保存后的绝对路径，退出码 0。
退出码：1 参数或前置检查失败 | 2 未生成图片 | 3 需要用户处理（网页后端：ChatGPT 未登录等）| 124 超时。
"""
import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import chatgpt_web  # noqa: E402

CODEX_HOME = pathlib.Path(os.environ.get("CODEX_HOME", pathlib.Path.home() / ".codex"))


def die(msg, code=1):
    print(f"imagegen: {msg}", file=sys.stderr)
    sys.exit(code)


def pick_backend(choice):
    choice = choice or os.environ.get("IMAGEGEN_BACKEND") or "auto"
    if choice not in ("auto", "web", "codex"):
        die(f"未知后端：{choice}（可选 auto、web、codex）")
    if choice == "auto":
        return "web" if chatgpt_web.find_ego() else "codex"
    return choice


def build_instruction(prompt, size, has_refs):
    lines = [
        "Call the built-in image_gen tool exactly once.",
        "Use the image description below as the prompt verbatim; do not rewrite, expand or translate it.",
        "Do not run shell commands, read files, load skills or ask questions.",
        "After the tool returns, reply with the single word DONE.",
    ]
    if has_refs:
        lines.append(
            "The attached images are inputs. The description states which image is the edit target "
            "and which are references; preserve everything the description does not ask to change."
        )
    if size:
        lines.append(f"Output size / aspect ratio: {size}.")
    return "\n".join(lines) + "\n\nImage description:\n" + prompt


def next_free(path: pathlib.Path) -> pathlib.Path:
    if not path.exists():
        return path
    i = 2
    while True:
        cand = path.with_name(f"{path.stem}-{i}{path.suffix}")
        if not cand.exists():
            return cand
        i += 1


def run_codex(prompt, out, refs, size, effort, timeout):
    """Codex CLI 后端，返回生成图片的路径列表。"""
    # Windows 上 npm 装的是 codex.cmd，只能按完整路径启动
    codex = shutil.which("codex")
    if not codex:
        die("未找到 codex 命令")
    # 只允许 ChatGPT 登录，避免误走 API 计费
    env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "OPENAI_BASE_URL")}
    status = subprocess.run([codex, "login", "status"], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
    if "ChatGPT" not in status.stdout + status.stderr:
        die("Codex 未以 ChatGPT 账号登录，已停止以免产生 API 费用。请先运行 codex login")

    cmd = [
        codex, "exec", "--json",
        "-s", "read-only",
        "--skip-git-repo-check",
        # 不加载 config.toml 里的 MCP、hooks 等，缩短启动时间、减少上下文；登录仍用 CODEX_HOME
        "--ignore-user-config",
        "-C", str(out.parent),
        "-c", f'model_reasoning_effort="{effort}"',
    ]
    for r in refs:
        cmd += ["-i", str(r)]
    # -i 是变长参数，必须用 -- 隔开；提示词用 - 从标准输入传入（Windows 的 .cmd 启动器会截断多行参数）
    cmd += ["--", "-"]

    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
            input=build_instruction(prompt, size, bool(refs)), timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        die(f"{timeout} 秒内未完成，可调大 --timeout", 124)

    thread_id, messages = None, []
    for line in proc.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        thread_id = thread_id or ev.get("thread_id")
        item = ev.get("item") or {}
        if item.get("type") == "agent_message":
            messages.append(item.get("text", "").strip())
    if not thread_id:
        die("未拿到 Codex 会话 ID：\n" + "\n".join(proc.stderr.splitlines()[-20:]), 2)

    # --json 事件流不含生图记录；按会话 ID 读会话日志，只取本次会话的图，不跨会话按时间猜
    saved, failures = [], []
    for rollout in CODEX_HOME.glob(f"sessions/*/*/*/rollout-*{thread_id}.jsonl"):
        for line in rollout.open(encoding="utf-8", errors="ignore"):
            if "image_gen" not in line:
                continue
            try:
                item = json.loads(line).get("payload", {}).get("item", {})
            except ValueError:
                continue
            if not str(item.get("kind", "")).startswith("image_gen"):
                continue
            if item.get("status") == "completed" and item.get("savedPath"):
                saved.append(pathlib.Path(item["savedPath"]))
            elif item.get("failure"):
                failures.append(str(item["failure"]))
    if not saved:
        saved = sorted((CODEX_HOME / "generated_images" / thread_id).glob("*.png"))
    saved = [p for p in dict.fromkeys(saved) if p.is_file()]

    if not saved:
        for f in failures:
            print(f"imagegen: 生成失败：{f}", file=sys.stderr)
        for m in messages:
            print(f"imagegen: Codex 回复：{m}", file=sys.stderr)
        print(f"imagegen: 未生成图片（codex 退出码 {proc.returncode}，会话 {thread_id}）", file=sys.stderr)
        sys.exit(2)
    return saved


def run_web(prompt, refs, size, timeout):
    try:
        return [pathlib.Path(p) for p in chatgpt_web.generate(prompt, None, refs, size, timeout)]
    except chatgpt_web.WebGenError as e:
        die(e.msg, e.code)


def main():
    ap = argparse.ArgumentParser(description="Generate or edit an image with the ChatGPT plan (web or Codex backend).")
    ap.add_argument("prompt", nargs="?", help="图片描述；传 - 则从 stdin 读取")
    ap.add_argument("-o", "--out", help="输出路径（PNG）")
    ap.add_argument("--ref", action="append", default=[], help="输入图片，可重复，最多 4 张")
    ap.add_argument("--size", help="尺寸或比例，如 16:9、1536x1024")
    ap.add_argument("--backend", help="auto（默认）、web 或 codex；也可用环境变量 IMAGEGEN_BACKEND")
    ap.add_argument("--effort", default="low", help="Codex 后端的推理强度，默认 low")
    ap.add_argument("--timeout", type=int, default=600, help="超时秒数，默认 600")
    ap.add_argument("--overwrite", action="store_true", help="覆盖已存在的输出文件")
    ap.add_argument("--close", action="store_true", help="关闭网页后端的 TaskSpace 后退出")
    a = ap.parse_args()

    if a.close:
        try:
            print(json.dumps(chatgpt_web.close_if_idle(), ensure_ascii=False))
        except chatgpt_web.WebGenError as e:
            die(e.msg, e.code)
        return
    if not a.prompt or not a.out:
        ap.error("需要提示词和 -o 输出路径")

    if a.prompt == "-":
        sys.stdin.reconfigure(encoding="utf-8")
    prompt = sys.stdin.read() if a.prompt == "-" else a.prompt
    if not prompt.strip():
        die("提示词为空")
    if len(a.ref) > 4:
        die("--ref 最多 4 张")
    refs = [pathlib.Path(r).expanduser().resolve() for r in a.ref]
    for r in refs:
        if not r.is_file():
            die(f"找不到输入图片：{r}")

    out = pathlib.Path(a.out).expanduser().resolve()
    if out.suffix.lower() != ".png":
        out = out.with_suffix(".png")
        print(f"imagegen: 输出统一为 PNG，改存为 {out.name}", file=sys.stderr)
    out.parent.mkdir(parents=True, exist_ok=True)

    backend = pick_backend(a.backend)
    if backend == "web":
        saved = run_web(prompt, refs, a.size, a.timeout)
    else:
        saved = run_codex(prompt, out, refs, a.size, a.effort, a.timeout)

    for i, src in enumerate(saved):
        dst = out if i == 0 else out.with_name(f"{out.stem}-{i + 1}{out.suffix}")
        if not a.overwrite:
            dst = next_free(dst)
        shutil.copyfile(src, dst)
        print(dst)
        if backend == "web":
            try:
                os.remove(src)
            except OSError:
                pass


if __name__ == "__main__":
    main()
