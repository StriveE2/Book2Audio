#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LLM 版剧本标注器：用大模型做上下文推断，补足规则版搞不定的两类错。

规则版的天花板（87.7%）来自：
  1. 称谓指代 —— 「妈，您吃。」要知道高悦是林深的母亲
  2. 自称混用 —— 「妈刚吃了饭」用第三人称自称
这两类需要人物关系与上下文语义，正是 LLM 擅长的。

错误分级（重要）：
- **致命**（401/402/403、余额不足、quota 用尽、账号停用）：不重试、不降级，
  立即停止并告警。继续跑只会产出一堆质量不可知的章节，或者白烧 GPU。
- **可重试**（429 速率限流、5xx、网络抖动）：指数退避后重试。
- **批次失败**（模型输出格式坏了、超长）：该批退回规则版，但整章标记
  degraded 并以退出码 4 结束，让调度器知道这一章质量打了折。

未知角色上报：
旧实现把人物表外的说话人一律强制写成「旁白」，导致新角色永远不会被发现，
只会被旁白的声音念过去（性别通常不对）。现在改为：允许模型输出人物表外的
名字，记录到 meta 的 unknown_speakers 并告警，由调度器决定补音色，
剧本本身仍写旁白以避免污染。

用法：
    set LLM_API_KEY=sk-xxx
    python tools\\annotate_llm.py --chapters data\\books\\某书\\chapters.json --seq 5 ^
        --base-url https://api.apihub.example/v1 --model some-model ^
        --out scripts\\某书\\chapter004.txt
"""
import argparse
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
AUDIOBOOK_ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import llm_config  # noqa: E402  统一配置解析：环境变量 > DPAPI 密文 > 旧版明文
from annotate import split_quotes, load_names  # noqa: E402

BATCH = 12
EXIT_OK = 0
EXIT_BAD_ARGS = 2
EXIT_DEGRADED = 4      # 用规则版兜底，质量下降但产物可用
EXIT_FATAL = 5         # 致命错误，流程必须停止

# 认证 / 付费 / 权限类错误：重试无意义，且绝不能降级继续跑
FATAL_STATUS = {401, 402, 403}
FATAL_KEYWORDS = (
    "insufficient balance", "insufficient_quota", "quota exceeded",
    "exceeded your current quota", "payment required", "billing",
    "account is suspended", "account deactivated", "arrearage", "in arrears",
    "余额不足", "欠费", "额度不足", "账户已停用",
)

SYSTEM = """你是一个中文小说角色标注器。给定本章人物表、最近几段已确认的说话人、以及待标注段落，
判断每段的说话人。

规则：
1. speaker 优先从人物表中选；无法确定时输出 "旁白"。
2. "旁白" 用于：环境描写、动作描写、心理活动（叙述者视角）。
3. 引号内的对白归说话人；引号外的叙述归旁白。一段里既有对白又有叙述时，speaker 填对白的说话人。
4. 段落开头呼唤对方（如"妈，""林深，""周姨，"）时，被呼唤的人是听者，不是说话人。
5. 说话人用第三人称自称（如"妈刚吃了饭"）时，说话人就是那个称谓对应的人，注意结合上下文判断。
6. 紧跟引号后面的名字通常是说话人（如："我来吧。"林深把碗端过去）。
7. 若上一段旁白正在描写某人，下一句引号通常由该人说。
8. 连续对白无标记时，注意问答交替。
9. 如果说话人确实是一个人物表里没有的新角色，输出该角色在原文中的称呼，
   并额外加 "unknown": true 字段。不要为了凑人物表而张冠李戴。

只输出 JSON 数组，不要任何解释、不要 markdown 代码块。格式：
[{"i":1,"speaker":"林深"},{"i":2,"speaker":"旁白"},{"i":3,"speaker":"方医生","unknown":true}]
"""


class FatalLLMError(Exception):
    """认证 / 欠费 / 权限类错误。出现即必须停机，不得降级。"""

    def __init__(self, code, detail):
        self.code = code
        self.detail = detail
        super().__init__(f"LLM 致命错误 HTTP {code}: {detail[:200]}")


def log(*args, **kwargs):
    kwargs.setdefault("flush", True)
    print(*args, file=sys.stderr, **kwargs)


def raise_alert(kind, message, extra=None):
    """写告警文件 + 控制台醒目输出 + 可选 webhook。"""
    alert_dir = os.path.join(AUDIOBOOK_ROOT, "logs", "alerts")
    os.makedirs(alert_dir, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    payload = {
        "kind": kind,
        "level": "FATAL" if kind in ("llm_fatal", "undefined_role") else "WARN",
        "message": message,
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if extra:
        payload.update(extra)
    path = os.path.join(alert_dir, f"ALERT_{stamp}_{kind}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)

    log("\n" + "=" * 68)
    log(f"[ALERT/{payload['level']}] {kind}")
    log(message)
    log(f"告警文件：{path}")
    log("=" * 68 + "\n")

    return path


def build_character_table(cast_path, restrict=None):
    """构造给模型看的人物表。

    restrict：全书正文里出现过的角色名集合。cast.json 是多本书共用的音色库，
    不筛的话模型会从别的书的名字里挑一个来填空（实测把牢房里说话的人标成了
    上一本书的角色「李博」），所以必须按本书正文过滤。
    """
    # 音色规格可能还不存在（刚清空数据、或还没设计音色）。
    # 标注只关心「谁说的这句话」，没有规格就该退化成不限制角色表，不能因此崩掉整条流水线。
    if not cast_path or not os.path.exists(cast_path):
        return "- 旁白（叙述者，非角色）", {"旁白"}
    try:
        data = json.load(open(cast_path, encoding="utf-8"))
    except (OSError, ValueError):
        return "- 旁白（叙述者，非角色）", {"旁白"}
    rows, names = [], set()
    for v in data.get("voices", []):
        if v["role"] == "旁白":
            continue
        if restrict is not None and v["role"] not in restrict:
            continue
        # 性别可能是空的（规格还没设计、或从 characters.json 临时补的角色名），
        # 这时候写「女」是错的，如实写「性别未知」。
        gender = {"male": "男", "female": "女"}.get(v.get("gender"), "性别未知")
        rows.append(f"- {v['role']}（{gender}，{v.get('age') or '?'}岁）")
        names.add(v["role"])
    rows.append("- 旁白（叙述者，非角色）")
    names.add("旁白")
    return "\n".join(rows), names


def _is_fatal(code, body):
    if code in FATAL_STATUS:
        return True
    low = (body or "").lower()
    return any(k in low for k in FATAL_KEYWORDS)


def call_llm(base_url, api_key, model, messages, timeout=120, retries=4):
    """调用 OpenAI 兼容接口。致命错误立即抛出，限流/5xx 指数退避。"""
    body = {"model": model, "messages": messages, "temperature": 0.1,
            "max_tokens": 1600, "stream": False}
    payload = json.dumps(body).encode("utf-8")
    delay = 6.0
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(
            base_url.rstrip("/") + "/chat/completions", data=payload,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {api_key}"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return data["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", "replace")
            except Exception:
                detail = str(exc)
            if _is_fatal(exc.code, detail):
                raise FatalLLMError(exc.code, detail or str(exc)) from None
            last = exc
            if exc.code in (429, 500, 502, 503, 504):
                log(f"    [retry] HTTP {exc.code}，{delay:.0f}s 后重试")
                time.sleep(delay)
                delay *= 2
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as exc:
            # Python 3.10 起 socket 超时抛 TimeoutError，它不继承 URLError，
            # 只捕获 URLError 会让一次读超时直接崩掉整个进程（实测第5章就这么挂的）。
            last = exc
            log(f"    [retry] {type(exc).__name__}: {exc}，{delay:.0f}s 后重试")
            time.sleep(delay)
            delay *= 2
    raise last


def parse_json_array(text):
    text = re.sub(r"```(?:json)?", "", text).strip()
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        raise ValueError("响应中没有 JSON 数组")
    return json.loads(text[start:end + 1])


def label_batch(paras, batch_idx, table, names, recent, base_url, api_key, model):
    """返回 (labels, unknowns)。unknowns 是人物表外被模型识别出的说话人。"""
    numbered = "\n".join(f"{i+1}. {p}" for i, p in enumerate(paras))
    user = (f"人物表：\n{table}\n\n"
            f"最近已确认的说话人（旧→新）：{'、'.join(recent) if recent else '（本章开头）'}\n\n"
            f"待标注段落（共 {len(paras)} 段）：\n{numbered}\n\n"
            f"输出 JSON 数组，每项对应一段，i 从 1 开始。")
    content = call_llm(base_url, api_key, model,
                       [{"role": "system", "content": SYSTEM},
                        {"role": "user", "content": user}])
    arr = parse_json_array(content)
    result, unknowns = {}, {}
    for item in arr:
        try:
            idx = int(item.get("i"))
            spk = str(item.get("speaker", "")).strip()
        except Exception:
            continue
        if not (1 <= idx <= len(paras)):
            continue
        if spk not in names:
            if spk and spk != "旁白":
                unknowns[spk] = unknowns.get(spk, 0) + 1
            spk = "旁白"
        result[idx] = spk
    missing = [i for i in range(1, len(paras) + 1) if i not in result]
    if missing:
        raise ValueError(f"第{batch_idx}批缺少 {len(missing)} 段的标注")
    return result, unknowns


def write_meta(out_path, meta):
    meta_path = os.path.splitext(out_path)[0] + ".meta.json"
    with open(meta_path, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=1)
    return meta_path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chapters", required=True)
    ap.add_argument("--seq", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--cast", default=os.path.join(AUDIOBOOK_ROOT, "data", "cast.json"))
    # 默认值统一从 llm_config 取。原来这里只读环境变量，结果设置页把 Key 加密写进
    # llm.json 后，任务仍然报「没有 API Key」——两边看的地方不是同一个。
    ap.add_argument("--base-url", default=llm_config.get_base_url())
    ap.add_argument("--model", default=llm_config.get_model())
    ap.add_argument("--api-key", default=llm_config.get_api_key()[0])
    ap.add_argument("--batch", type=int, default=BATCH)
    ap.add_argument("--delay", type=float, default=3.0, help="批次之间的间隔秒数，规避限流")
    args = ap.parse_args()

    if not args.api_key:
        log("[ERROR] 没有可用的 API Key。请在 Web 设置页填写并保存（会用 DPAPI 加密存到 "
            "data\\llm.json），或设置环境变量 LLM_API_KEY，或传 --api-key")
        return EXIT_BAD_ARGS
    if not args.base_url:
        log("[ERROR] 未配置 base_url（data\\llm.json 或 LLM_BASE_URL）")
        return EXIT_BAD_ARGS

    chapters = json.load(open(args.chapters, encoding="utf-8"))
    if not 1 <= args.seq <= len(chapters):
        log(f"[ERROR] --seq {args.seq} 超出范围（本书共 {len(chapters)} 节，有效 1..{len(chapters)}）")
        return EXIT_BAD_ARGS
    ch = chapters[args.seq - 1]
    paras = [p.strip() for p in ch["text"].splitlines() if p.strip()]
    # 人物表只保留本书正文里出现过的名字，避免模型从别的书里挑名字填空
    book_text = "\n".join(c.get("text", "") for c in chapters)
    # 音色规格可能为空（刚清空数据、还没设计音色）。标注真正需要的是「这本书有哪些人」，
    # 这个信息 characters.json 里有——用它临时补一份人物表，别让标注退化成只剩旁白。
    cast_path = args.cast
    cast_all = []
    if os.path.exists(cast_path):
        try:
            cast_all = json.load(open(cast_path, encoding="utf-8")).get("voices", [])
        except (OSError, ValueError):
            cast_all = []
    if not cast_all:
        chars_path = os.path.join(os.path.dirname(os.path.abspath(args.chapters)),
                                  "characters.json")
        if os.path.exists(chars_path):
            try:
                chars = json.load(open(chars_path, encoding="utf-8"))
            except (OSError, ValueError):
                chars = []
            rows = [{"role": c.get("name"), "gender": "", "age": ""}
                    for c in chars if isinstance(c, dict) and c.get("name")]
            if rows:
                cast_path = os.path.join(tempfile.gettempdir(), "b2a_cast_fallback.json")
                with open(cast_path, "w", encoding="utf-8") as fh:
                    json.dump({"voices": rows}, fh, ensure_ascii=False)
                cast_all = rows
                log(f"[WARN] 音色规格为空，本次用 characters.json 的 {len(rows)} 个角色名作人物表")
    restrict = {v["role"] for v in cast_all if v["role"] in book_text}
    table, names = build_character_table(cast_path, restrict=restrict)

    log(f"《{ch['title']}》 {len(paras)} 段 | 模型 {args.model} | 每批 {args.batch} 段")

    labels, recent, failed = {}, [], []
    unknowns = {}
    t0 = time.time()
    try:
        for start in range(0, len(paras), args.batch):
            chunk = paras[start:start + args.batch]
            bn = start // args.batch + 1
            try:
                res, unk = label_batch(chunk, bn, table, names, recent,
                                       args.base_url, args.api_key, args.model)
                for i, spk in res.items():
                    labels[start + i - 1] = spk
                for k, v in unk.items():
                    unknowns[k] = unknowns.get(k, 0) + v
                recent = (recent + [res[i] for i in sorted(res)])[-5:]
                log(f"  批{bn}: {len(chunk)} 段 OK  ({time.time()-t0:.1f}s)")
            except FatalLLMError:
                raise
            except (urllib.error.URLError, urllib.error.HTTPError, ValueError,
                    KeyError, TimeoutError) as exc:
                failed.append({"batch": bn, "error": str(exc)[:120]})
                log(f"  批{bn}: 失败 -> {exc}")
            time.sleep(args.delay)
    except FatalLLMError as exc:
        msg = (f"外部 LLM 不可用（{exc}）。\n"
               f"已停止标注，本章不产出剧本，流程应中断；已完成的章节产物保持原样。\n"
               f"请检查账户余额 / API Key / 服务状态后重跑。")
        raise_alert("llm_fatal", msg, {
            "chapter": ch["title"], "seq": args.seq, "model": args.model,
            "base_url": args.base_url, "out": args.out, "detail": exc.detail[:500],
        })
        return EXIT_FATAL

    base_meta = {
        "chapter": ch["title"], "seq": args.seq, "model": args.model,
        "base_url": args.base_url, "batches": (len(paras) + args.batch - 1) // args.batch,
        "failed_batches": failed, "unknown_speakers": unknowns,
        "elapsed": round(time.time() - t0, 1),
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }

    if unknowns:
        detail = "、".join(f"{k}×{v}" for k, v in sorted(unknowns.items(), key=lambda x: -x[1]))
        raise_alert("unknown_speakers",
                    f"《{ch['title']}》出现人物表外的说话人：{detail}\n"
                    f"这些台词目前按旁白处理，可能造成性别错配。\n"
                    f"建议补音色：build_cast.py --only \"{','.join(unknowns)}\"",
                    {"chapter": ch["title"], "seq": args.seq, "unknown_speakers": unknowns})

    # 失败批次的兜底：整章退回规则版，但必须标记降级
    if failed:
        from annotate import annotate_chapter
        rule_lines, _ = annotate_chapter(ch["text"], load_names(cast_path))
        os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            for role, text in rule_lines:
                f.write(f"{role}|{text}|ZH|1.0\n")
        meta = dict(base_meta, mode="rule", degraded=True,
                    degraded_reason=f"{len(failed)} 批 LLM 失败，整章退回规则版")
        write_meta(args.out, meta)
        log(f"  {len(failed)} 批失败，整章改用规则版兜底（{len(rule_lines)} 段）")
        log(f"已输出（规则版，质量降级）: {args.out}")
        return EXIT_DEGRADED

    # 按段落切分写盘：引号归说话人，引号外归旁白
    out_lines = []
    for i, para in enumerate(paras):
        spk = labels.get(i) or "旁白"
        for is_quote, seg in split_quotes(para):
            role = spk if is_quote else "旁白"
            if len(seg.strip()) >= 1:
                out_lines.append((role, seg.strip()))

    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        for role, text in out_lines:
            f.write(f"{role}|{text}|ZH|1.0\n")

    write_meta(args.out, dict(base_meta, mode="llm", degraded=False))

    from collections import Counter
    cnt = Counter(r for r, _ in out_lines)
    log(f"\n输出 {len(out_lines)} 段 → {args.out}")
    for r, c in cnt.most_common(8):
        log(f"  {r:<8}{c:>5}")
    log(f"耗时 {time.time()-t0:.1f}s")
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
