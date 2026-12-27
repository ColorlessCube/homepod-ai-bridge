'use strict';
'require view';
'require form';
'require uci';
'require rpc';
'require ui';

var callDevices = rpc.declare({
	object: 'luci.homepod-ai',
	method: 'devices',
	expect: { devices: [] }
});

var callStatus = rpc.declare({
	object: 'luci.homepod-ai',
	method: 'status'
});

var callPull = rpc.declare({
	object: 'luci.homepod-ai',
	method: 'pull'
});

var callRestart = rpc.declare({
	object: 'luci.homepod-ai',
	method: 'restart'
});

function esc(v) {
	return String(v == null ? '' : v).replace(/[&<>"]/g, function(c) {
		return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c];
	});
}

return view.extend({
	load: function() {
		return Promise.all([
			uci.load('homepod-ai'),
			callDevices().catch(function() { return []; }),
			callStatus().catch(function() { return {}; })
		]);
	},

	render: function(data) {
		var devices = data[1] || [];
		var status = data[2] || {};
		var m, s, o;

		m = new form.Map('homepod-ai', _('HomePod AI 桥接（一体化路由器插件）'),
			_('直接在路由器本机一键运行完整 HomePod 代理、语音大脑与内置语音识别引擎，并按局域网 MAC 地址分流选中的 HomePod 流量——无需在局域网其他设备另行部署 Docker。'));

		// 顶部运行概览与快捷入口
		s = m.section(form.NamedSection, 'config', 'main', _('运行概览'));
		s.anonymous = false;
		s.addremove = false;

		o = s.option(form.DummyValue, '_status', _('当前状态'));
		o.rawhtml = true;
		o.cfgvalue = function() {
			var engineText = status.run_mode === 'remote'
				? (status.proxy_ok ? '<span style="color:#16a34a;font-weight:600">外部主机在线</span>' : '<span style="color:#dc2626">外部主机离线</span>')
				: (!status.docker_ok
					? '<span style="color:#dc2626;font-weight:600">缺少路由器本机容器环境（请确认已启用 dockerd）</span>'
					: (status.engine_running && status.brain_ok && status.proxy_ok
						? '<span style="color:#16a34a;font-weight:600">内置服务运行中</span>'
						: (status.engine_running
							? '<span style="color:#d97706;font-weight:600">内置服务启动中</span>'
							: '<span style="color:#6b7280">内置服务未启动</span>')));
			var fwText = status.running
				? '<span style="color:#16a34a;font-weight:600">分流规则已生效</span>'
				: '<span style="color:#6b7280">未启用分流</span>';
			var info = [
				engineText,
				fwText + '（' + esc(status.backend || '未知') + '）',
				'已选 HomePod：' + ((status.macs && status.macs.length) || 0) + ' 台',
				'已转发包数：' + (status.redirected_packets || 0)
			].join(' ｜ ');
			return '<div>' + info + '</div>';
		};

		o = s.option(form.Button, '_open_console', _('语音大脑控制台'));
		o.inputtitle = _('打开统一网页控制台（配置 AI / Jev / 语音合成 / 设备）');
		o.inputstyle = 'apply';
		o.onclick = function() {
			var host = (status.run_mode === 'remote' && status.remote_host) ? status.remote_host : window.location.hostname;
			var port = status.console_port || 8790;
			window.open('http://' + host + ':' + port + '/', '_blank');
		};

		o = s.option(form.Button, '_pull', _('镜像管理'));
		o.inputtitle = _('拉取 / 更新内置一体化镜像');
		o.inputstyle = 'action';
		o.onclick = function() {
			ui.addNotification(null, E('p', _('正在拉取镜像，请稍候…')), 'info');
			return callPull().then(function(res) {
				ui.addNotification(null, E('p', res.ok ? _('镜像已更新完成。') : _('拉取失败：') + (res.output || '')), res.ok ? 'info' : 'warning');
			});
		};

		// 核心运行设置
		s = m.section(form.NamedSection, 'config', 'main', _('内置服务与运行设置'));
		s.anonymous = false;
		s.addremove = false;

		o = s.option(form.Flag, 'enabled', _('启用 HomePod AI 桥接'));
		o.rmempty = false;

		o = s.option(form.ListValue, 'run_mode', _('运行方式'));
		o.value('builtin', _('路由器本机一体运行（默认，不需要在别处部署 Docker）'));
		o.value('remote', _('高级：仅作路由器导流，连接局域网另一台主机'));
		o.default = 'builtin';

		o = s.option(form.Value, 'admin_token', _('网页控制台登录令牌'),
			_('打开语音大脑控制台（默认 8790 端口）时输入的密码；留空时首次启动会自动生成并显示在「状态与日志」页。'));
		o.password = true;
		o.depends('run_mode', 'builtin');

		o = s.option(form.Value, 'data_dir', _('数据存放目录'),
			_('保存配置、密钥、对话记录与本地离线语音模型。iStoreOS 建议选择外挂硬盘或大容量分区路径（如 /mnt/sata1/homepod-ai）。'));
		o.default = '/opt/homepod-ai';
		o.depends('run_mode', 'builtin');

		o = s.option(form.Value, 'image', _('内置一体化镜像地址'),
			_('支持填写 GitHub 仓库镜像地址、国内镜像加速地址，或已导入本机的镜像名。'));
		o.default = 'ghcr.io/aha-duoduoduo/homepod-ai-bridge:latest';
		o.depends('run_mode', 'builtin');

		o = s.option(form.Value, 'remote_host', _('外部代理主机 IP'),
			_('仅在「外部主机模式」下填写运行 Docker 的局域网主机 IP（自动启用发夹 NAT）。'));
		o.datatype = 'ip4addr';
		o.depends('run_mode', 'remote');

		o = s.option(form.Value, 'console_port', _('统一网页控制台端口'));
		o.datatype = 'port';
		o.default = '8790';

		o = s.option(form.Value, 'proxy_tls_port', _('本机直连加密端口'));
		o.datatype = 'port';
		o.default = '45674';

		o = s.option(form.Value, 'lan_iface', _('局域网网桥接口'));
		o.default = 'br-lan';
		o.rmempty = false;

		// 选择局域网 HomePod MAC 地址与分流规则
		s = m.section(form.NamedSection, 'config', 'main', _('选择要接入的 HomePod（按 MAC 地址）'),
			_('只对选中的 HomePod 生效，家里手机、电脑的 Siri 与系统升级完全不受影响。'));
		s.anonymous = false;
		s.addremove = false;

		o = s.option(form.DynamicList, 'mac', _('已选 HomePod MAC 列表'));
		o.datatype = 'macaddr';
		o.placeholder = 'AA:BB:CC:DD:EE:FF';
		devices.forEach(function(dev) {
			var label = dev.mac + ' — ' + (dev.hostname || '未知主机名') +
				(dev.ip ? ' (' + dev.ip + ')' : '') +
				(dev.likely_homepod ? ' ★ 疑似 HomePod' : '');
			o.value(dev.mac, label);
		});

		o = s.option(form.ListValue, 'proxy_mode', _('流量导入范围'));
		o.value('all_443', _('转发选中 HomePod 的全部 TCP 443（最通用，内置引擎按 SNI 自动分流与原样转发）'));
		o.value('siri_only', _('仅转发 Siri 域名（需 dnsmasq-full 支持 nftset/ipset）'));
		o.default = 'all_443';

		o = s.option(form.Flag, 'block_quic', _('限制选中 HomePod 的 QUIC（UDP 443）'),
			_('让 HomePod 优先使用 TCP 443 经本机代理转发，避免跳过分流规则。'));
		o.default = '1';

		o = s.option(form.Flag, 'block_ipv6', _('限制选中 HomePod 的 IPv6 443 流量'),
			_('让选中的 HomePod 优先回退到 IPv4 进入代理，不影响其他设备的 IPv6。'));
		o.default = '1';

		o = s.option(form.Flag, 'block_updates', _('过滤选中 HomePod 的苹果系统更新域名'),
			_('避免 HomePod 自动升级到不再适用旧版证书链兼容模式的新系统；不影响手机和电脑升级。'));
		o.default = '1';

		o = s.option(form.DummyValue, '_lan_table', _('局域网已发现设备参考'));
		o.rawhtml = true;
		o.cfgvalue = function() {
			if (!devices.length) {
				return '<em>未读取到 DHCP 租约或 ARP 表项，请手动填写 HomePod 的 MAC 地址。</em>';
			}
			var rows = devices.map(function(d) {
				var badge = d.likely_homepod ? ' <strong>[HomePod]</strong>' : '';
				return '<tr><td><code>' + esc(d.mac) + '</code></td><td>' + esc(d.ip || '-') + '</td><td>' + esc(d.hostname || '-') + badge + '</td><td>' + esc(d.state || '-') + '</td></tr>';
			}).join('');
			return '<table class="table"><thead><tr class="tr table-titles"><th class="th">MAC 地址</th><th class="th">局域网 IP</th><th class="th">主机名</th><th class="th">状态</th></tr></thead><tbody>' + rows + '</tbody></table>';
		};

		return m.render();
	},

	handleSaveApply: function(ev, mode) {
		return this.handleSave(ev).then(function() {
			return callRestart();
		}).then(function(res) {
			if (res && res.ok) {
				ui.addNotification(null, E('p', _('已保存配置并启动内置服务与防火墙规则。')), 'info');
			} else {
				ui.addNotification(null, E('p', _('配置已保存，但启动服务时遇到问题：') + ((res && res.output) || '请查看状态与日志页')), 'warning');
			}
		});
	}
});
