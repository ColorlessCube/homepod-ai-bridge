'use strict';
'require view';
'require rpc';
'require ui';

var callStatus = rpc.declare({
	object: 'luci.homepod-ai',
	method: 'status'
});

var callLogs = rpc.declare({
	object: 'luci.homepod-ai',
	method: 'logs',
	expect: { logs: '' }
});

var callRestart = rpc.declare({
	object: 'luci.homepod-ai',
	method: 'restart'
});

function formatBytes(bytes) {
	bytes = Number(bytes) || 0;
	if (bytes < 1024) return bytes + ' B';
	if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
	return (bytes / (1024 * 1024)).toFixed(2) + ' MB';
}

return view.extend({
	load: function() {
		return Promise.all([
			callStatus().catch(function() { return {}; }),
			callLogs().catch(function() { return ''; })
		]);
	},

	render: function(data) {
		var st = data[0] || {};
		var logs = data[1] || '';
		var host = (st.run_mode === 'remote' && st.remote_host) ? st.remote_host : window.location.hostname;
		var consoleUrl = 'http://' + host + ':' + (st.console_port || 8790) + '/';

		var rows = [
			['运行方式', st.run_mode === 'remote' ? '外部主机转发' : '路由器本机一体运行'],
			['本机容器环境', st.docker_ok ? '可用' : '不可用（未检测到 dockerd）'],
			['内置引擎状态', st.engine_running ? '运行中' : '未运行'],
			['语音大脑状态', st.brain_ok ? '正常' : '未就绪'],
			['代理服务状态', st.proxy_ok ? '正常' : '未就绪'],
			['分流规则状态', (st.running ? '已生效' : '未启用') + '（' + (st.backend || '未知') + '）'],
			['数据目录', st.data_dir || '/opt/homepod-ai'],
			['内置镜像', st.image || '-'],
			['已分流 MAC 列表', (st.macs && st.macs.length) ? st.macs.join(', ') : '无'],
			['累计转发流量', (st.redirected_packets || 0) + ' 包（' + formatBytes(st.redirected_bytes) + '）'],
			['累计过滤（QUIC / IPv6 / 更新）', (st.blocked_packets || 0) + ' 包']
		];

		return E('div', { 'class': 'cbi-map' }, [
			E('h2', {}, _('HomePod AI 桥接 — 状态与日志')),
			E('div', { 'class': 'cbi-section' }, [
				E('table', { 'class': 'table' },
					rows.map(function(pair) {
						return E('tr', { 'class': 'tr' }, [
							E('td', { 'class': 'td left', 'width': '30%' }, pair[0]),
							E('td', { 'class': 'td left' }, E('strong', {}, pair[1]))
						]);
					})
				),
				E('div', { 'style': 'margin-top:14px;display:flex;gap:10px;flex-wrap:wrap' }, [
					E('a', {
						'class': 'btn cbi-button cbi-button-apply',
						'href': consoleUrl,
						'target': '_blank'
					}, _('打开统一网页控制台')),
					E('button', {
						'class': 'btn cbi-button cbi-button-action',
						'click': function() {
							return callRestart().then(function(res) {
								ui.addNotification(null, E('p', res && res.ok ? _('服务与防火墙规则已重新启动。') : _('重启失败：') + ((res && res.output) || '')), res && res.ok ? 'info' : 'warning');
								window.location.reload();
							});
						}
					}, _('重启服务与规则'))
				])
			]),
			E('div', { 'class': 'cbi-section' }, [
				E('h3', {}, _('内置服务最近日志（含自动生成的登录令牌提示）')),
				E('pre', { 'style': 'overflow:auto;max-height:360px;padding:12px;background:#111;color:#ddd;border-radius:4px;' },
					logs || '（暂无容器日志）')
			]),
			E('div', { 'class': 'cbi-section' }, [
				E('h3', {}, _('当前生效的防火墙规则')),
				E('pre', { 'style': 'overflow:auto;max-height:360px;padding:12px;background:#111;color:#ddd;border-radius:4px;' },
					st.rules_preview || '（当前未启用规则）')
			])
		]);
	},

	handleSaveApply: null,
	handleSave: null,
	handleReset: null
});
