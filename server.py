#!/usr/bin/env python3
import base64
import hashlib
import json
import mimetypes
import os
import re
import socket
import subprocess
import tempfile
import urllib.error
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer


ARK_ENDPOINT = "https://ark.cn-beijing.volces.com/api/v3/responses"
ARK_MODEL = "ep-20260319162917-dts86"
DESIGNER_GUIDELINES_PATH = os.path.join(os.path.dirname(__file__), "figma-plugin", "DESIGNER_GUIDELINES.md")


def read_json_body(handler):
    length = int(handler.headers.get("Content-Length", "0"))
    if length <= 0:
        return {}
    return json.loads(handler.rfile.read(length).decode("utf-8"))


def send_json(handler, status, payload):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
    except BrokenPipeError:
        pass


def extract_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = [extract_text(item) for item in value]
        return "\n".join(part for part in parts if part)
    if isinstance(value, dict):
        for key in ("output_text", "text"):
            item = value.get(key)
            if isinstance(item, str):
                return item
        parts = [extract_text(item) for item in value.values()]
        return "\n".join(part for part in parts if part)
    return ""


def parse_json_text(text):
    cleaned = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", cleaned, flags=re.S)
    if fenced:
        cleaned = fenced.group(1).strip()
    if not cleaned.startswith("{"):
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start >= 0 and end > start:
            cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def parse_line_report(text):
    report = {"scores": {}, "issues": [], "journey": []}
    last_label = text.rfind("\nLABEL|")
    if last_label >= 0:
        text = text[last_label + 1 :]
    elif text.startswith("LABEL|"):
        text = text
    for raw_line in text.splitlines():
        line = raw_line.strip().strip("`").replace("｜", "|")
        if not line or "|" not in line:
            continue
        parts = [part.strip() for part in line.split("|")]
        key = re.sub(r"[\s:：_-]+", "", parts[0].upper())
        if "LABEL" in key and len(parts) >= 2:
            report["label"] = parts[1]
        elif "SUMMARY" in key and len(parts) >= 2:
            report["summary"] = "|".join(parts[1:]).strip()
        elif "SCORE" in key and len(parts) >= 2:
            score_numbers = []
            for part in parts[1:]:
                score_numbers.extend(re.findall(r"\d+(?:\.\d+)?", part))
            while len(score_numbers) < 3:
                score_numbers.append(70)
            report["scores"] = {
                "effectiveness": score_numbers[0],
                "usability": score_numbers[1],
                "beauty": score_numbers[2],
            }
        elif "ISSUE" in key and len(parts) >= 3:
            numbers = []
            severity_map = {"高": "high", "中": "medium", "低": "low", "严重": "high", "一般": "medium", "轻微": "low"}
            severity = parts[1]
            content_start = 2
            if severity not in ("high", "medium", "low") and severity not in severity_map:
                key_severity = re.search(r"(high|medium|low|高|中|低|严重|一般|轻微)", key, flags=re.I)
                if key_severity:
                    severity = key_severity.group(1).lower()
                    content_start = 1
            coordinate_parts = parts[-4:] if len(parts) >= content_start + 6 else []
            for part in coordinate_parts:
                numbers.extend(re.findall(r"-?\d+(?:\.\d+)?", part))
            while len(numbers) < 4:
                numbers.append(None)
            report["issues"].append(
                {
                    "severity": severity_map.get(severity, severity),
                    "title": parts[content_start],
                    "detail": parts[content_start + 1] if len(parts) > content_start + 1 else "",
                    "box": {
                        "x": numbers[0],
                        "y": numbers[1],
                        "w": numbers[2],
                        "h": numbers[3],
                    },
                }
            )
        elif "STEP" in key and len(parts) >= 3:
            if len(parts) >= 4 and re.fullmatch(r"\d+", parts[1]):
                report["journey"].append({"title": parts[2], "detail": "|".join(parts[3:]).strip()})
            elif re.fullmatch(r"\d+", parts[1]):
                report["journey"].append({"title": parts[2], "detail": parts[2]})
            else:
                report["journey"].append({"title": parts[1], "detail": "|".join(parts[2:]).strip()})
    if not (report.get("summary") and report.get("scores")):
        raise ValueError("model output did not match line protocol")
    return report


def parse_model_report(text):
    try:
        return parse_json_text(text)
    except Exception:
        return parse_line_report(text)


def clamp_number(value, default, low=0, high=100):
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def text_similarity(left, right):
    """Estimate overlap between two short Chinese UI strings."""
    left = re.sub(r"[\W_]+", "", str(left or "").lower())
    right = re.sub(r"[\W_]+", "", str(right or "").lower())
    if not left or not right:
        return 0
    if left in right or right in left:
        return min(len(left), len(right)) / max(len(left), len(right))
    left_pairs = {left[index : index + 2] for index in range(max(1, len(left) - 1))}
    right_pairs = {right[index : index + 2] for index in range(max(1, len(right) - 1))}
    return len(left_pairs & right_pairs) / max(1, len(left_pairs | right_pairs))


def normalize_box_number(value, default, low=0, high=100):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if abs(number) > 100:
        number = number / 10
    return clamp_number(number, default, low, high)


def normalize_report(report, preserve_empty_issues=False):
    scores = report.get("scores") or {}
    if isinstance(scores, list):
        scores = {
            "effectiveness": scores[0] if len(scores) > 0 else 70,
            "usability": scores[1] if len(scores) > 1 else 70,
            "beauty": scores[2] if len(scores) > 2 else 70,
        }

    issues = []
    for issue in (report.get("issues") or [])[:5]:
        if not isinstance(issue, dict):
            continue
        box = issue.get("box") or {}
        issues.append(
            {
                "severity": issue.get("severity") if issue.get("severity") in ("high", "medium", "low") else "medium",
                "title": str(issue.get("title") or "未命名问题")[:80],
                "detail": str(issue.get("detail") or issue.get("description") or "")[:420],
                "box": {
                    "x": normalize_box_number(box.get("x"), 12),
                    "y": normalize_box_number(box.get("y"), 18),
                    "w": normalize_box_number(box.get("w"), 76, 8, 96),
                    "h": normalize_box_number(box.get("h"), 12, 5, 80),
                },
            }
        )

    journey = []
    for step in (report.get("journey") or [])[:6]:
        if isinstance(step, dict):
            title = str(step.get("title") or "观察步骤")[:60]
            detail = str(step.get("detail") or step.get("description") or "")[:260]
            if text_similarity(title, detail) >= 0.48:
                detail = ""
            journey.append({"title": title, "detail": detail})
        elif isinstance(step, list) and len(step) >= 2:
            journey.append({"title": str(step[0])[:60], "detail": str(step[1])[:260]})

    if not issues and not preserve_empty_issues:
        issues.append(
            {
                "severity": "medium",
                "title": "模型未返回明确问题",
                "detail": "可以尝试补充更具体的功能目标，或上传更完整的页面截图。",
                "box": {"x": 12, "y": 18, "w": 76, "h": 18},
            }
        )
    if not journey:
        journey.append({"title": "浏览设计稿", "detail": "模型已完成整体观察，但没有拆出明确路径步骤。"})

    unique_issues = []
    seen_issue_titles = set()
    for issue in issues:
        key = issue["title"][:24]
        if key in seen_issue_titles:
            continue
        seen_issue_titles.add(key)
        unique_issues.append(issue)

    unique_journey = []
    seen_steps = set()
    for step in journey:
        key = step["title"][:24]
        if key in seen_steps:
            continue
        seen_steps.add(key)
        unique_journey.append(step)

    return {
        "source": "ark",
        "label": str(report.get("label") or report.get("persona") or "虚拟用户")[:40],
        "summary": str(report.get("summary") or "模型已完成本轮设计评审。")[:500],
        "scores": [
            clamp_number(scores.get("effectiveness"), 70),
            clamp_number(scores.get("usability"), 70),
            clamp_number(scores.get("beauty"), 70),
        ],
        "issues": unique_issues,
        "journey": unique_journey,
    }


def make_prompt(payload):
    personas = {
        "newbie": "新用户：首次进入，缺少业务背景，会先判断页面在做什么、自己该点哪里。",
        "busy": "高频运营：目标明确，关注效率、批量操作、复用能力和状态反馈。",
        "careful": "谨慎决策者：会反复核对规则、价格、权限、失败后果和可撤销性。",
    }
    if payload.get("persona") == "custom" and str(payload.get("customPersona") or "").strip():
        custom_name = str(payload.get("customPersonaName") or "自定义用户").strip()
        custom_description = str(payload.get("customPersona")).strip()
        persona = f"{custom_name}：{custom_description}"
    else:
        persona = personas.get(payload.get("persona"), personas["newbie"])
    dimensions = "、".join(payload.get("dimensions") or ["有效性", "易用性", "美观度", "转化风险"])
    compact_output = """
【Figma 插件精简输出】
- SUMMARY 必须是 12 个汉字以内的直接结论，不要使用标点凑字数。
- ISSUE 最多 2 行；设计没有明显问题时不要输出 ISSUE。
- STEP 输出 2-4 行，按真实查看和点击顺序描述行动路线。
""" if payload.get("compactOutput") else ""
    return f"""
你是一个真实用户，正在参与一个 App/网页 的可用性测试。

请完全沉浸在给定的【用户画像】中进行思考。

功能名称：{payload.get("taskName") or "未命名功能"}
用户画像：{persona}
本轮目标：{payload.get("goal") or "判断用户能否理解页面并顺利完成下一步"}
观察维度：{dimensions}
{compact_output}

【默认行为：没耐心模式】
- 只给页面一次快速扫视的机会，不主动替页面补全含义。
- 主要目标、关键入口或点击后果需要猜测时，立即记录犹豫。
- 最多尝试两个连续动作；仍无法确认下一步时，停止探索并明确说出会放弃或跳出。
- 用户画像中的“雷点”是高敏感触发器；截图中确实出现时，必须体现在 SUMMARY、STEP 或 ISSUE 中。
- 严格不等于故意挑错；截图已经足够清楚时，仍可以没有 ISSUE。

【你的任务】
1. 浏览提供的页面截图。
2. 理解页面内容，尝试完成本轮目标。
3. 记录你的真实操作步骤、想法、疑惑和吐槽。

【绝对禁忌】
- 严禁使用任何专业设计术语。
- 严禁讨论：信息架构、视觉层级、交互规范、可用性原则、留白、对齐等。
- 严禁虚构画面中不存在的按钮或文字。

【你只需描述】
- 我第一眼被什么吸引了
- 我把这个页面理解成了什么
- 我打算点哪里
- 我为什么卡住了/犹豫了/觉得奇怪

如果页面设计得很好，也允许没有问题；但不得因为“整体还行”忽略真实的理解、查找或信任阻力。

【输出格式要求】
请严格按下面的行格式输出。不要输出 Markdown 代码块，不要加解释，正文描述中严禁使用竖线“|”。
快速判断，不要展开推理。必须输出 1 行 LABEL、1 行 SUMMARY、1 行 SCORE、2 行 STEP。ISSUE 最多输出 1 行，没有问题可以不输出 ISSUE。
坐标请使用 0-1000 的相对千分比坐标 [x, y, w, h]，原点在左上角。

LABEL|用户画像名称
SUMMARY|用第一人称写一句整体第一感受，例如：字太小了看着好累，或者 看起来挺简单的
SCORE|我觉得目标是否清楚0-100|我觉得操作是否顺畅0-100|我觉得页面看着是否舒服0-100
STEP|1|4-10个字的动作标题|用第一人称补充这一步看见了什么、为什么这样做。不要重复动作标题。
ISSUE|high/medium/low|元素描述|我卡住/犹豫的原因，例如：我以为右上角的X是关闭，结果点了没反应|x|y|w|h
STEP|2|4-10个字的动作标题|如果没有遇到问题，补充下一步的判断或犹豫，不要重复动作标题。
ISSUE|high/medium/low|元素描述|卡住的原因，如果没有问题，此行可省略|x|y|w|h
""".strip()


def make_multi_persona_prompt(payload):
    personas = payload.get("personas") or []
    persona_lines = "\n".join(
        f"- {item.get('name') or '虚拟用户'}：{item.get('description') or ''}"
        for item in personas
        if isinstance(item, dict)
    )
    persona_names = [str(item.get("name") or "虚拟用户")[:40] for item in personas if isinstance(item, dict)]
    return f"""
你正在同时模拟多个真实用户，对同一张 App/网页截图进行可用性测试。

功能名称：{payload.get('taskName') or '未命名功能'}
本轮目标：{payload.get('goal') or '判断用户能否理解页面并顺利完成下一步'}

【用户画像】
{persona_lines}

【画像差异要求】
- 必须让每个用户独立判断，不得把第一个用户的结论改写后复用给其他用户。
- 每个用户先确定自己此刻最想完成的任务，再只优先查看自己关注的信息。
- 只有某个摩擦会影响该用户的核心目标、加重常见顾虑或触发雷点时，才记录为 ISSUE。
- 多个用户可以关注同一页面区域，但必须分别说明他为什么关注、阻碍了什么目标，以及他会继续、犹豫还是离开。
- 不要为了制造差异而虚构问题；没有明显问题的用户必须返回空 issues。
- 对比所有结果后再输出；如果两个用户的 issue 标题和原因都完全相同，说明还没有完成画像化判断，必须重新检查。

【默认行为：没耐心模式】
- 每个用户只快速扫视一次，不替页面补全含义，最多尝试两个连续动作。
- 触发画像中的雷点时，明确表达犹豫、放弃、跳出或改用其他方案。
- 禁止使用信息架构、视觉层级、交互规范、留白、对齐等专业设计术语。
- 禁止虚构截图中不存在的按钮、文字或交互。

只输出严格 JSON，不要 Markdown。reports 必须按以下顺序覆盖所有画像：{json.dumps(persona_names, ensure_ascii=False)}
{{
  "reports": [
    {{
      "label": "用户画像名称",
      "personaGoal": "这个用户此刻最想完成的事",
      "attention": "这个用户优先查看的信息",
      "summary": "12个汉字以内的第一人称结论",
      "scores": {{"effectiveness": 70, "usability": 70, "beauty": 70}},
      "issues": [
        {{"severity":"high|medium|low", "title":"具体页面元素", "detail":"第一人称说明对该画像特有目标的影响", "box":{{"x":0,"y":0,"w":0,"h":0}}}}
      ],
      "journey": [
        {{"title":"4-10字动作", "detail":"第一人称说明为什么这样做"}},
        {{"title":"4-10字动作", "detail":"第一人称说明继续、犹豫或离开"}}
      ]
    }}
  ]
}}

每个用户最多输出 1 个最影响自己的 issue，journey 固定输出 2 步。坐标使用 0-1000 相对千分比。
""".strip()


def normalize_multi_persona_reports(parsed, personas):
    raw_reports = parsed.get("reports") or []
    reports_by_label = {
        str(report.get("label") or report.get("persona") or "")[:40]: report
        for report in raw_reports
        if isinstance(report, dict)
    }
    normalized = []
    for index, persona in enumerate(personas):
        name = str(persona.get("name") or "虚拟用户")[:40]
        report = reports_by_label.get(name)
        if report is None and index < len(raw_reports) and isinstance(raw_reports[index], dict):
            report = raw_reports[index]
        if report is None:
            report = {"label": name, "summary": "本轮未返回明确判断", "issues": [], "journey": []}
        report = dict(report)
        report["label"] = name
        normalized.append(normalize_report(report, preserve_empty_issues=True))
    return normalized


def load_designer_guidelines():
    try:
        with open(DESIGNER_GUIDELINES_PATH, "r", encoding="utf-8") as guidelines_file:
            return guidelines_file.read().strip()
    except OSError:
        return "重点检查任务层级、信息结构、排版可读性、色彩对比、布局间距、组件样式和文案反馈。"


def make_design_tips_prompt():
    guidelines = load_designer_guidelines()
    return f"""
你是一名克制、务实的产品界面设计评审员。请只依据下面的设计规范检查截图是否符合基本设计要求。

【设计规范】
{guidelines}

【评审要求】
- 只评价截图中确实可见的内容，不猜测交互或隐藏状态。
- 只指出设计中存在的问题，不描述、不肯定做得好的部分。
- 优先指出最影响任务完成、理解效率或视觉可信度的 1-2 个问题，并给出具体修改方向。
- 如果截图中没有明显问题，将 hasIssue 设为 false 且 tips 留空，不要输出表扬，也不要为了完成任务而虚构问题。
- 使用设计师容易理解的中文，可以使用必要的设计术语，但不要堆砌术语。
- 有问题时控制在 60-140 个汉字的一段话内。
- 不要给分数，不要使用 Markdown，不要分条，不要复述规范。

只输出 JSON：{{"hasIssue":true,"tips":"一段完整的设计评审意见"}}
没有明显设计问题时必须输出：{{"hasIssue":false,"tips":""}}
""".strip()


def make_compare_check_prompt(payload):
    count = len(comparison_candidates(payload))
    return f"""
你只负责判断这 {count} 张产品页面截图是否适合做同类方案对比。

可比的含义：两者在完成相同或高度相似的用户任务，属于相同产品场景和流程阶段。
不要因为颜色、文案或布局不同而判定为不可比，这些正是需要对比的内容。
只有主要任务、页面类型或产品场景明显不同时才返回 false。

只输出 JSON，不要 Markdown：
{{"comparable":true,"confidence":0.9,"reason":"所有页面都是同一任务的方案"}}
""".strip()


def make_compare_review_prompt(payload):
    personas = payload.get("personas") or [{"name": "虚拟用户"}]
    persona_lines = "\n".join(f"- {item.get('name')}: {item.get('description') or ''}" for item in personas)
    candidates = comparison_candidates(payload)
    names = [str(item.get("name") or f"页面{index + 1}")[:100] for index, item in enumerate(candidates)]
    candidate_lines = "\n".join(f"- 索引 {index}: {json.dumps(name, ensure_ascii=False)}" for index, name in enumerate(names))
    example_winner = "1" if len(names) > 1 else "0"
    choice_options = "|".join([str(index) for index in range(len(names))] + ["tie"])
    return f"""
你是一组真实用户，正在对比 {len(names)} 个同类产品页面。
截图顺序和 Frame 名称：
{candidate_lines}

用户画像：
{persona_lines}

评审目标：{payload.get('goal') or '判断哪个方案更容易完成主要任务'}

所有用户默认处于没耐心模式：每个页面只快速扫视一次，不替页面补全含义，最多尝试两个连续动作。主要入口、操作后果或关键信息需要猜测时立即记录犹豫；触发画像中的“雷点”时，该用户应明确表达放弃、跳出或改选其他方案。不要为了严格而虚构问题。

请先分别尝试完成每个方案中的主要任务，然后做定性决策。
不要输出分数、百分比、星级或任何定量评分。
不要使用专业设计术语。不要虚构截图中不存在的按钮或文案。
所有面向用户的文字必须使用上述 Frame 名称指代页面，禁止使用字母或“第几个方案”代称。
字段 winner、choice 和 favors 只使用候选索引字符串（0 到 {len(names) - 1}）或 tie，它们只是内部结构值。

输出严格 JSON，不要 Markdown。格式：
{{
  "comparable":true,
  "comparisonReason":"所有页面是否属于同一任务和流程阶段",
  "winner":"{choice_options}",
  "verdict":{json.dumps(names[min(1, len(names) - 1)] + "更优", ensure_ascii=False)},
  "reason":"一句直接说明整体原因",
  "votes":[
    {{"persona":"画像名称","choice":"{choice_options}","reason":"用第一人称说明选择原因"}}
  ],
  "differences":[
    {{
      "title":"找到主要入口",
      "summary":"用 Frame 名称说明各方案在这一步的差异",
      "favors":"{choice_options}",
      "opinions":[
        {{"persona":"画像名称","text":"该鸭鸭在这一步的具体操作或意见"}}
      ]
    }}
  ]
}}

要求：
- 先判断页面是否可比：只有主要任务、页面类型或产品场景明显不同时 comparable 才为 false。不要因为颜色、文案或布局不同而判定不可比。
- comparable 为 false 时，winner 输出 tie，votes 和 differences 输出空数组，不再继续评审。
- votes 覆盖所有给定画像。
- differences 只输出最关键的 2 个真实任务步骤，按操作顺序排列。
- 每个 difference 的 opinions 必须覆盖所有画像，每只鸭只写一句最有代表性的操作或意见。
- winner 可以是 tie，不要强行分胜负。
- verdict、reason、votes.reason、differences.title、differences.summary 和 opinions.text 都只能使用 Frame 名称，不得出现索引或字母代称。
""".strip()


def call_ark_multimodal(api_key, images, prompt, max_output_tokens=900):
    content = []
    for image_url in images:
        content.append({"type": "input_image", "image_url": image_url, "detail": "low"})
    content.append({"type": "input_text", "text": prompt})
    ark_payload = {
        "model": ARK_MODEL,
        "max_output_tokens": max_output_tokens,
        "temperature": 0,
        "thinking": {"type": "disabled"},
        "input": [{"role": "user", "content": content}],
    }
    request = urllib.request.Request(
        ARK_ENDPOINT,
        data=json.dumps(ark_payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request) as response:
        return json.loads(response.read().decode("utf-8"))


def comparison_candidates(payload):
    candidates = payload.get("candidates")
    if isinstance(candidates, list):
        return [item for item in candidates if isinstance(item, dict)]
    return [item for item in (payload.get("candidateA"), payload.get("candidateB")) if isinstance(item, dict) and item]


def normalize_comparison(report, personas, candidate_count=2):
    allowed = {str(index) for index in range(candidate_count)} | {"tie"}
    legacy_choices = {"A": "0", "B": "1"}
    winner = str(report.get("winner") or "tie")
    winner = legacy_choices.get(winner, winner)
    if winner not in allowed:
        winner = "tie"
    persona_names = [str(item.get("name") or "虚拟用户")[:40] for item in personas]

    votes_by_name = {}
    for vote in report.get("votes") or []:
        if not isinstance(vote, dict):
            continue
        name = str(vote.get("persona") or "")[:40]
        choice = legacy_choices.get(str(vote.get("choice") or "tie"), str(vote.get("choice") or "tie"))
        votes_by_name[name] = {
            "persona": name,
            "choice": choice if choice in allowed else "tie",
            "reason": str(vote.get("reason") or "没有说明原因")[:180],
        }
    votes = [votes_by_name.get(name, {"persona": name, "choice": "tie", "reason": "这两个方案差不多"}) for name in persona_names]

    differences = []
    for item in (report.get("differences") or [])[:3]:
        if not isinstance(item, dict):
            continue
        opinions_by_name = {}
        for opinion in item.get("opinions") or []:
            if isinstance(opinion, dict):
                name = str(opinion.get("persona") or "")[:40]
                opinions_by_name[name] = str(opinion.get("text") or "")[:220]
        differences.append({
            "title": str(item.get("title") or "关键步骤")[:60],
            "summary": str(item.get("summary") or "两个方案在这一步的体验不同")[:260],
            "favors": legacy_choices.get(str(item.get("favors") or "tie"), str(item.get("favors") or "tie")) if legacy_choices.get(str(item.get("favors") or "tie"), str(item.get("favors") or "tie")) in allowed else "tie",
            "opinions": [
                {"persona": name, "text": opinions_by_name.get(name) or "这一步的差异对我影响不大"}
                for name in persona_names
            ],
        })

    return {
        "comparable": report.get("comparable") is not False,
        "comparisonReason": str(report.get("comparisonReason") or report.get("comparison_reason") or "")[:280],
        "winner": winner,
        "verdict": str(report.get("verdict") or (f"方案 {winner} 更优" if winner != "tie" else "两个方案差不多"))[:80],
        "reason": str(report.get("reason") or "鸭鸭们已完成对比")[:280],
        "votes": votes,
        "differences": differences,
    }


def compressed_image_path(path):
    full_path = os.path.abspath(path)
    if not full_path.startswith(os.getcwd()):
        raise ValueError("image path is outside workspace")
    cache_dir = os.path.join(tempfile.gettempdir(), "design-review-images")
    os.makedirs(cache_dir, exist_ok=True)
    base = re.sub(r"[^A-Za-z0-9_.-]+", "_", os.path.basename(full_path))
    digest = hashlib.sha1(full_path.encode("utf-8")).hexdigest()[:10]
    output = os.path.join(cache_dir, f"fast-v2-{digest}-{base}.jpg")
    if os.path.exists(output) and os.path.getmtime(output) >= os.path.getmtime(full_path):
        return output
    subprocess.run(
        ["sips", "-s", "format", "jpeg", "-s", "formatOptions", "58", "-Z", "512", full_path, "--out", output],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return output


def local_image_to_data_url(path):
    full_path = compressed_image_path(path)
    mime = mimetypes.guess_type(full_path)[0] or "image/jpeg"
    with open(full_path, "rb") as image:
        encoded = base64.b64encode(image.read()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


class Handler(SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    def do_POST(self):
        if self.path not in ("/api/review", "/api/review/personas", "/api/design-tips", "/api/compare/check", "/api/compare/review"):
            send_json(self, 404, {"error": "not found"})
            return

        api_key = os.environ.get("ARK_API_KEY")
        if not api_key:
            send_json(self, 500, {"error": "missing ARK_API_KEY"})
            return

        try:
            payload = read_json_body(self)
            if self.path in ("/api/compare/check", "/api/compare/review"):
                candidates = comparison_candidates(payload)
                if len(candidates) < 2 or len(candidates) > 3:
                    send_json(self, 400, {"error": "comparison requires 2 to 3 images"})
                    return
                images = []
                for candidate in candidates:
                    image = candidate.get("imageDataUrl") or candidate.get("imageUrl")
                    if not image and candidate.get("imagePath"):
                        image = local_image_to_data_url(candidate.get("imagePath"))
                    if not image:
                        send_json(self, 400, {"error": "each comparison candidate requires an image"})
                        return
                    images.append(image)

                if self.path == "/api/compare/check":
                    raw = call_ark_multimodal(api_key, images, make_compare_check_prompt(payload), 180)
                    text = extract_text(raw)
                    parsed = parse_json_text(text)
                    confidence = max(0, min(1, float(parsed.get("confidence", 0))))
                    result = {
                        "comparable": parsed.get("comparable") is True and confidence >= 0.65,
                        "confidence": confidence,
                        "reason": str(parsed.get("reason") or "")[:300],
                    }
                    send_json(self, 200, {"comparisonCheck": result})
                    return

                personas = payload.get("personas") or [{"name": "虚拟用户"}]
                raw = call_ark_multimodal(api_key, images, make_compare_review_prompt(payload), 900)
                text = extract_text(raw)
                parsed = parse_json_text(text)
                comparison = normalize_comparison(parsed, personas, len(candidates))
                send_json(self, 200, {"comparison": comparison, "rawText": text})
                return

            image_url = payload.get("imageDataUrl") or payload.get("imageUrl")
            if not image_url:
                image_path = payload.get("imagePath") or "新手开播准备.png"
                image_url = local_image_to_data_url(image_path)

            if self.path == "/api/review/personas":
                personas = [item for item in (payload.get("personas") or []) if isinstance(item, dict)]
                if len(personas) < 2 or len(personas) > 6:
                    send_json(self, 400, {"error": "multi-persona review requires 2 to 6 personas"})
                    return
                raw = call_ark_multimodal(api_key, [image_url], make_multi_persona_prompt(payload), 1800)
                text = extract_text(raw)
                parsed = parse_json_text(text)
                reports = normalize_multi_persona_reports(parsed, personas)
                send_json(self, 200, {"reports": reports, "rawText": text})
                return

            if self.path == "/api/design-tips":
                raw = call_ark_multimodal(api_key, [image_url], make_design_tips_prompt(), 320)
                text = extract_text(raw)
                parsed = parse_json_text(text)
                tips = re.sub(r"\s+", " ", str(parsed.get("tips") or "")).strip()[:500]
                has_issue_value = parsed.get("hasIssue")
                if isinstance(has_issue_value, bool):
                    has_issue = has_issue_value
                else:
                    has_issue = bool(tips) and "暂未发现明显" not in tips
                if has_issue and not tips:
                    raise ValueError("model returned empty design tips")
                send_json(self, 200, {"hasDesignIssue": has_issue, "designTips": tips if has_issue else ""})
                return

            ark_payload = {
                "model": ARK_MODEL,
                "max_output_tokens": 600,
                "temperature": 0,
                "thinking": {"type": "disabled"},
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_image", "image_url": image_url, "detail": "low"},
                            {"type": "input_text", "text": make_prompt(payload)},
                        ],
                    }
                ],
            }
            request = urllib.request.Request(
                ARK_ENDPOINT,
                data=json.dumps(ark_payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(request) as response:
                raw = json.loads(response.read().decode("utf-8"))

            text = extract_text(raw)
            try:
                parsed = parse_model_report(text)
            except Exception as error:
                send_json(
                    self,
                    502,
                    {
                        "error": f"model returned unparseable output: {error}",
                        "rawText": text[:4000],
                    },
                )
                return
            report = normalize_report(parsed, preserve_empty_issues=payload.get("compactOutput") is True)
            send_json(self, 200, {"report": report, "rawText": text})
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            send_json(self, error.code, {"error": "ark request failed", "detail": detail[:1200]})
        except Exception as error:
            send_json(self, 500, {"error": str(error)})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "4173"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Serving on http://127.0.0.1:{port}")
    server.serve_forever()
