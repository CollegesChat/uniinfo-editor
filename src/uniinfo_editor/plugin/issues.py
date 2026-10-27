"""GitHub issue 号 Tab 补全（可选依赖 pygithub，未装时静默降级）。

启动时一次性拉取全部 open issue 缓存到内存；补全只读缓存，不触发任何 IO。
"""

import logging
import os

import click

from ..logging_setup import logger

_ISSUES_REPO = 'CollegesChat/university-information'
_ISSUE_COMPLETION_LIMIT = 20
_ISSUE_TITLE_MAX = 40

_issue_items: list[tuple[str, str]] = []  # [(number, title)]
_issues_load_failed = False


def _truncate(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + '…'


def _load_issues_once() -> None:
    """启动时调用一次：装了 pygithub 就拉取全部 open issue，失败报错并不再重试。"""
    global _issue_items, _issues_load_failed
    if _issues_load_failed:
        return
    try:
        from github import Github, GithubRetry  # ty: ignore[unresolved-import]  # 可选依赖，未装时静默降级
    except ImportError:
        return  # 未装 issues 插件，静默跳过

    # 屏蔽 PyGithub 的 "Request ... failed with" 重复日志（INFO 级），我们自己有 WARNING
    logging.getLogger('github.GithubRetry').setLevel(logging.WARNING)

    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    try:
        # retry=0 禁用自动重试：403 限流/404/超时都立即抛，避免启动卡住
        no_retry = GithubRetry(total=0)
        gh = Github(token, retry=no_retry) if token else Github(retry=no_retry)
        issues = gh.get_repo(_ISSUES_REPO).get_issues(state='open')
        _issue_items = [
            (str(i.number), i.title or '') for i in issues if i.pull_request is None
        ]
    except Exception as e:  # noqa: BLE001
        logger.warning(f'获取 GitHub issue 列表失败，issue 补全不可用: {e!r}')
        _issues_load_failed = True


def issue_ids_completion(
    ctx: click.Context, param: click.Parameter, incomplete: str
) -> list:
    """issue 号 Tab 补全回调（纯内存，不触发网络）。

    - del：id 已填后才补 issue。
    - normalize / rename：前 1（--id）/ 2（普通）个是校名，之后才补 issue。
    - 返回 (value, meta) tuple：click_repl 只对 tuple 取第二项作 display_meta，
      CompletionItem.help 会被忽略。
    """
    cmd = ctx.command.name

    if cmd == 'del':
        if not ctx.params.get('id'):
            return []
        used = set(ctx.params.get('issue_ids') or ())
    elif cmd in ('normalize', 'rename'):
        has_id = bool(ctx.params.get('answer_ids'))
        min_args = 1 if has_id else 2
        # click 把位置参数解析到 ctx.params['args']，ctx.args 始终为空
        all_args = ctx.params.get('args') or ()
        if len(all_args) < min_args:
            return []
        used = set(all_args[min_args:])
    else:
        used = set()

    if incomplete and not incomplete[0].isdigit():
        return []

    matched = [
        (num, title)
        for num, title in _issue_items
        if num.startswith(incomplete) and num not in used
    ][:_ISSUE_COMPLETION_LIMIT]

    return [(num, _truncate(title, _ISSUE_TITLE_MAX)) for num, title in matched]
