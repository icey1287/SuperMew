"""在一次 System One 调用中判断证据覆盖和问题歧义。"""

from openai import OpenAI


def evidence_confidence(
    client: OpenAI,
    *,
    model: str,
    question: str,
    evidence: str,
    timeout: float,
) -> float:
    result = client.post(
        "/systemone",
        cast_to=dict[str, object],
        options={"timeout": timeout},
        body={
            "model": model,
            "state": {"当前问题": question, "原文": evidence},
            "questions": {
                "covered": {
                    "type": "noul",
                    "instructions": "给出的原文是否明确、充分地回答了当前问题的全部内容？",
                    "criteria": {
                        "true": "对象、版本和条件一致，每一个问题都得到原文直接支持，可以据此回答。",
                        "false": "遗漏或缺少任何所问事实，只有相关词、对象或版本不匹配、需要猜测，或者有相互矛盾的记载。",
                    },
                },
                "clear": {
                    "type": "noul",
                    "instructions": "要查询的对象和范围是否明确，无需向用户澄清？",
                    "criteria": {
                        "true": "用户指明对象和范围，原文可以确定唯一答案。",
                        "false": "指代不明、缺少必要条件，存在多个符合条件的对象或用户还需要做选择。",
                    },
                },
            },
        },
    )
    answers = result["answers"]
    scores = [answers[name]["noul"] for name in ("covered", "clear")]
    if not all(type(value) in (float, int) and 0 <= value <= 1 for value in scores):
        raise ValueError("System One returned an invalid probability")
    return min(scores)
