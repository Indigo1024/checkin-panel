from fastapi import APIRouter, Request

from web.database import get_all_accounts, get_checkin_logs, get_log_count
from web.failure_reason import summarize_reason

router = APIRouter()

PAGE_SIZE = 50


def _build_page_items(current_page: int, total_pages: int) -> list[int | str]:
    """生成带省略号的折叠页码列表，避免页数多时撑爆底部导航。"""
    if total_pages <= 7:
        return list(range(1, total_pages + 1))
    pages = sorted({1, total_pages, current_page, max(1, current_page - 1), min(total_pages, current_page + 1)})
    if current_page <= 3:
        pages = sorted(set(pages) | {2, 3, 4})
    elif current_page >= total_pages - 2:
        pages = sorted(set(pages) | {total_pages - 3, total_pages - 2, total_pages - 1})
    items: list[int | str] = []
    for p in pages:
        if items and isinstance(items[-1], int) and p - items[-1] > 1:
            items.append('...')
        items.append(p)
    return items


@router.get('/logs')
async def logs_page(request: Request, page: int = 1, status: str = '', account_id: str = ''):
    from web.app import templates
    accounts = await get_all_accounts()
    acc_id = int(account_id) if account_id.isdigit() else None

    total = await get_log_count(account_id=acc_id, status=status or None)
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total_pages))

    logs = await get_checkin_logs(limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE,
                                  account_id=acc_id, status=status or None)
    for log in logs:
        log.update(summarize_reason(log.get('status'), log.get('message')))

    return templates.TemplateResponse(request=request, name='logs.html', context={
        'logs': logs, 'accounts': accounts,
        'page': page, 'current_page': page, 'total_pages': total_pages, 'total': total,
        'page_items': _build_page_items(page, total_pages),
        'filter_status': status, 'filter_account': account_id or '',
        'active_page': 'logs',
    })
