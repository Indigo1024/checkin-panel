// Toast notification - clean neutral style
function showToast(message, type = 'success') {
	const container = document.getElementById('toast-container');
	if (!container) return;
	const toast = document.createElement('div');
	const styles = type === 'success'
		? 'bg-emerald-50 text-emerald-900 border-emerald-200'
		: type === 'error'
			? 'bg-rose-50 text-rose-900 border-rose-200'
			: 'bg-sky-50 text-sky-900 border-sky-200';

	toast.className = `toast ${styles} border rounded-xl px-4 py-3 shadow-md text-sm font-medium flex items-center gap-2`;
	toast.textContent = message;
	container.appendChild(toast);
	setTimeout(() => toast.remove(), 3200);
}

// Check-in all accounts
async function runCheckinAll() {
	const btn = document.getElementById('btn-checkin-all');
	if (btn) {
		btn.disabled = true;
		btn.innerHTML = '<svg class="animate-spin w-4 h-4 mr-2 shrink-0" fill="none" viewBox="0 0 24 24"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4z"></path></svg>签到中...';
	}
	try {
		const res = await fetch('/api/checkin/all', { method: 'POST' });
		const result = await res.json();
		if (result.success) {
			showToast(`签到完成：${result.success_count}/${result.total_count} 成功`, 'success');
			setTimeout(() => location.reload(), 1500);
		} else {
			showToast(result.message || '签到失败', 'error');
		}
	} catch (e) {
		showToast('请求失败：' + e.message, 'error');
	} finally {
		if (btn) {
			btn.disabled = false;
			btn.innerHTML = '<svg class="w-4 h-4 mr-2 shrink-0" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" d="M5 13l4 4L19 7"/></svg>立即全部签到';
		}
	}
}

// Check-in single account
async function runCheckinSingle(accountId) {
	showToast('正在执行签到...', 'info');
	try {
		const res = await fetch(`/api/checkin/${accountId}`, { method: 'POST' });
		const result = await res.json();
		if (result.status === 'already_checked_in') {
			showToast('今日已签到', 'info');
			setTimeout(() => location.reload(), 1200);
		} else if (result.status === 'deferred') {
			showToast('命中限流，已延后等待补跑', 'info');
			setTimeout(() => location.reload(), 1400);
		} else if (result.status === 'success' || result.success) {
			showToast('签到成功', 'success');
			setTimeout(() => location.reload(), 1500);
		} else {
			showToast(result.message || '签到失败', 'error');
		}
	} catch (e) {
		showToast('请求失败：' + e.message, 'error');
	}
}
