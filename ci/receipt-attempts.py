"""从同一次运行的各轮尝试中选出每个服务最后一次成功的收据，支持 Re-run failed jobs。"""
import json
import re


def attempt_number(value):
    if not isinstance(value, str) or not re.fullmatch('[1-9][0-9]*', value):
        raise ValueError('RECEIPT_ATTEMPT_INVALID')
    return int(value)


def select(folder, env):
    """返回 {服务: 收据}，每个服务只保留尝试序号最大的一份。

    整批重跑会重新生成计划（PLAN_ATTEMPT 变大），早于当前计划的收据一律忽略，不能混入新计划；
    只重跑失败任务时计划沿用原尝试，已成功服务的收据随之保留。来源、摘要等字段仍由调用方逐项核验。
    """
    current = attempt_number(env['GITHUB_RUN_ATTEMPT'])
    planned = attempt_number(env['PLAN_ATTEMPT'])
    if planned > current:
        raise ValueError('RECEIPT_ATTEMPT_INVALID')
    selected, seen = {}, set()
    for path in sorted(folder.rglob('*.json')):
        if path.name == 'source-build-plan.json':
            continue
        item = json.loads(path.read_text())
        attempt = attempt_number(item['attempt'])
        if (item['service'], attempt) in seen:
            raise ValueError('RECEIPT_DUPLICATED')
        seen.add((item['service'], attempt))
        if item['runID'] != env['GITHUB_RUN_ID'] or attempt > current:
            raise ValueError('RECEIPT_RUN_MISMATCH')
        if attempt < planned:
            continue
        previous = selected.get(item['service'])
        if not previous or previous[0] < attempt:
            selected[item['service']] = (attempt, item)
    return {name: item for name, (_, item) in selected.items()}
