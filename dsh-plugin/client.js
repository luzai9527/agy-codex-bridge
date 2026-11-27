// DSH Desktop 0.2.2+ Cordis plugin: tri-bridge-bootstrap (Client half)
// Option A: keeps native DSH "新会话 / 新增项目" untouched, and adds explicit
// local-desktop UI entries for synchronous Tri-Harness (DSH + Codex + AGY) setup:
//   1. Sidebar top-row compact button beside "新会话": 新增三端项目
//   2. Workspace context menu: 新建三端联调会话 / 新增三端项目…
//   3. Session & conversation header context menu: 补齐并绑定 Codex + AGY

window.__ModuleLoader__.load({
  id: 'tri-bridge-bootstrap',
  factory: (require) => {
    const React = require('react');
    const { createElement: h, Fragment, useState, useCallback } = React;

    const ROUTE_PREFIX = '/api/tri-bridge-bootstrap';
    const CSS_ID = 'tri-bridge-bootstrap/client.css';
    const ICON_KEY = 'tri-bridge.bootstrap';
    const POLL_INTERVAL_MS = 1200;
    const POLL_TIMEOUT_MS = 185_000;

    if (
      typeof document !== 'undefined' &&
      document.querySelector('style[data-plugin-css=' + JSON.stringify(CSS_ID) + ']') === null
    ) {
      const tag = document.createElement('style');
      tag.dataset.plugin = 'tri-bridge-bootstrap';
      tag.dataset.pluginCss = CSS_ID;
      tag.textContent = [
        '.tbb-btn{flex:none;display:inline-flex;align-items:center;justify-content:center;gap:5px;width:36px;height:36px;padding:0;box-sizing:border-box;border:0.5px solid transparent;border-radius:var(--dsw-radius-md,12px);background:transparent;color:var(--dsw-alias-label-primary);font-size:12px;font-weight:500;line-height:1;white-space:nowrap;cursor:pointer;transition:background-color 120ms ease,opacity 120ms ease}',
        '.tbb-btn.tbb-wide{width:auto;height:38px;padding:0 9px;border-color:var(--dsw-alias-border-l3);background:var(--dsw-alias-button-elevated-fill)}',
        '@media (hover:hover){.tbb-btn:hover:not(:disabled){background:var(--dsw-alias-interactive-bg-hover)}.tbb-btn.tbb-wide:hover:not(:disabled){background:var(--dsw-alias-button-floating-hover)}}',
        "[data-platform='darwin'] .tbb-btn.tbb-wide{background:var(--dsw-specific-sidebar-glass-fill,var(--dsw-alias-button-elevated-fill))}",
        "@media (hover:hover){[data-platform='darwin'] .tbb-btn.tbb-wide:hover:not(:disabled){background:var(--dsw-specific-sidebar-glass-hover,var(--dsw-alias-button-floating-hover))}}",
        '.tbb-btn:focus-visible{outline:var(--dsw-focus-ring-width,2px) solid var(--dsw-focus-ring-color,var(--dsw-alias-state-business-primary));outline-offset:-2px}',
        '.tbb-btn:disabled{opacity:0.6;cursor:wait}',
        '.tbb-spin{animation:tbb-rotate 1s linear infinite}',
        '@keyframes tbb-rotate{from{transform:rotate(0deg)}to{transform:rotate(360deg)}}',
      ].join('');
      document.head.appendChild(tag);
    }

    function isLocalDesktopHost() {
      if (typeof window === 'undefined') return false;
      const proto = String(window.location?.protocol || '').toLowerCase();
      const host = String(window.location?.hostname || '').toLowerCase();
      if (proto === 'dsh-app:' && host === 'app') return true;
      if (proto === 'file:') return true;
      if (host === '127.0.0.1' || host === 'localhost' || host === '::1' || host === '[::1]') return true;
      if (/^127(\.\d{1,3}){3}$/.test(host)) return true;
      return false;
    }

    function basenameOf(path) {
      if (typeof path !== 'string' || !path) return '项目';
      const cleaned = path.replace(/\/+$/, '');
      const parts = cleaned.split('/');
      return parts[parts.length - 1] || cleaned;
    }

    function TriMeshIcon({ size = 14, spinning = false }) {
      return h(
        'svg',
        {
          width: size,
          height: size,
          viewBox: '0 0 16 16',
          fill: 'none',
          'aria-hidden': 'true',
          className: spinning ? 'tbb-spin' : undefined,
        },
        h('path', {
          d: 'M8 3.2L3.3 11.4M8 3.2L12.7 11.4M3.3 11.4H12.7',
          stroke: 'currentColor',
          strokeWidth: 1.3,
          strokeLinecap: 'round',
        }),
        h('circle', { cx: 8, cy: 3.2, r: 1.8, fill: 'currentColor' }),
        h('circle', { cx: 3.3, cy: 11.4, r: 1.8, fill: 'currentColor' }),
        h('circle', { cx: 12.7, cy: 11.4, r: 1.8, fill: 'currentColor' }),
      );
    }

    function notify(ctx, text, success) {
      try {
        ctx.contextMenus?.notify?.(text, Boolean(success));
      } catch {
        // Fallback silently if notice overlay unavailable.
      }
    }

    async function pickDirectory(ctx) {
      if (typeof ctx.uiWorkspace?.pickDirectory === 'function') {
        try {
          return await ctx.uiWorkspace.pickDirectory();
        } catch {
          // Fall through to prompt when native picker is unavailable (e.g. web tab).
        }
      }
      if (typeof window !== 'undefined' && typeof window.prompt === 'function') {
        const entered = window.prompt('请输入项目目录的绝对路径（如 /path/to/your/project）：', '');
        if (entered === null) return null;
        return entered.trim() || null;
      }
      return null;
    }

    async function openSessionWhenReady(ctx, sessionId) {
      const deadline = Date.now() + 3000;
      while (Date.now() < deadline) {
        try {
          const snap = ctx.sessions?.list?.getSnapshot?.();
          if (snap?.byId && Object.prototype.hasOwnProperty.call(snap.byId, sessionId)) {
            ctx.uiWorkspace.openSession(sessionId);
            return true;
          }
        } catch {
          // Retry until session catalog reflects newly created session.
        }
        await new Promise((resolve) => setTimeout(resolve, 100));
      }
      try {
        ctx.uiWorkspace.openSession(sessionId);
        return true;
      } catch {
        return false;
      }
    }

    function formatSuccessMessage(result, fallbackLabel) {
      const gid = result?.group_id || fallbackLabel;
      const codex = result?.codex || {};
      const agy = result?.agy || {};
      const codexState = codex.already_bound
        ? 'Codex已绑定'
        : codex.created
          ? 'Codex新建'
          : 'Codex复用';
      const agyState = agy.already_bound
        ? 'AGY已绑定'
        : agy.createdConversation
          ? 'AGY新建'
          : 'AGY复用';
      return `三端联调就绪（${gid}）：${codexState} + ${agyState}`;
    }

    async function pollJob(ctx, jobId, label) {
      const deadline = Date.now() + POLL_TIMEOUT_MS;
      while (Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, POLL_INTERVAL_MS));
        let data;
        try {
          const resp = await fetch(`${ROUTE_PREFIX}/job?id=${encodeURIComponent(jobId)}`, {
            cache: 'no-store',
            credentials: 'same-origin',
          });
          if (!resp.ok) continue;
          data = await resp.json();
        } catch {
          continue;
        }
        const job = data?.job;
        if (!job) continue;
        if (job.status === 'succeeded') {
          notify(ctx, formatSuccessMessage(job.result, label), true);
          return job;
        }
        if (job.status === 'failed') {
          notify(ctx, `三端同步建组失败（${label}）：${job.error || '未知错误'}`, false);
          return job;
        }
      }
      notify(ctx, `三端同步建组仍在后台运行或已超时（${label}），可稍后点击“补齐并绑定”复核`, false);
      return null;
    }

    async function startBootstrap(ctx, payload, label) {
      const resp = await fetch(`${ROUTE_PREFIX}/start`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        credentials: 'same-origin',
        cache: 'no-store',
        body: JSON.stringify(payload),
      });
      let data = null;
      try {
        data = await resp.json();
      } catch {
        data = null;
      }
      if (!resp.ok || !data?.ok || !data.jobId) {
        const err = data?.error || `HTTP ${resp.status}`;
        notify(ctx, `无法启动三端同步建组：${err}`, false);
        return null;
      }
      if (data.deduplicated) {
        notify(ctx, `该会话已在同步 Codex + AGY（${label}），请等待完成通知…`, true);
      } else {
        notify(ctx, `已开始同步 Codex + AGY（${label}），完成后将自动通知…`, true);
      }
      void pollJob(ctx, data.jobId, label);
      return data;
    }

    function createActions(ctx) {
      async function runNewTriProject() {
        const chosen = await pickDirectory(ctx);
        if (!chosen) return;
        const dir = String(chosen).trim();
        if (!dir.startsWith('/')) {
          notify(ctx, `目录路径必须是绝对路径：${dir}`, false);
          return;
        }
        const ws = await ctx.workspaces.create({ path: dir });
        const sessionId = await ctx.sessions.create({ workspaceId: ws.workspaceId });
        await openSessionWhenReady(ctx, sessionId);
        const label = ws.title || basenameOf(ws.path || dir);
        await startBootstrap(
          ctx,
          {
            mode: 'new-project',
            projectPath: ws.path || dir,
            workspaceId: ws.workspaceId,
            sessionId,
            name: label,
            reuseExisting: false,
          },
          label,
        );
      }

      async function runNewTriSession({ workspaceId, path, displayTitle }) {
        const sessionId = await ctx.sessions.create({ workspaceId });
        await openSessionWhenReady(ctx, sessionId);
        const label = displayTitle || basenameOf(path);
        await startBootstrap(
          ctx,
          {
            mode: 'new-session',
            projectPath: path,
            workspaceId,
            sessionId,
            name: label,
            reuseExisting: false,
          },
          label,
        );
      }

      async function runBindExistingSession({ sessionId, displayTitle }) {
        const sessionsSnap = ctx.sessions?.list?.getSnapshot?.();
        const summary = sessionsSnap?.byId?.[sessionId] || null;
        const workspacesSnap = ctx.workspaces?.list?.getSnapshot?.();
        const ws = Array.isArray(workspacesSnap?.items)
          ? workspacesSnap.items.find((item) => Array.isArray(item?.sessionIds) && item.sessionIds.includes(sessionId))
          : null;
        const projectPath = ws?.path || summary?.cwd || undefined;
        const workspaceId = ws?.workspaceId || undefined;
        const label = displayTitle || summary?.displayTitle || ws?.title || sessionId;
        await startBootstrap(
          ctx,
          {
            mode: 'bind-existing',
            projectPath,
            workspaceId,
            sessionId,
            name: ws?.title || undefined,
            sessionTitle: label,
            reuseExisting: true,
          },
          label,
        );
      }

      return { runNewTriProject, runNewTriSession, runBindExistingSession };
    }

    function makeSidebarAction(actions) {
      return function NewTriProjectAction(props) {
        const { wide, useRemoteAccess, children } = props;
        const [busy, setBusy] = useState(false);
        const canCreateWorkspace = typeof useRemoteAccess === 'function' ? useRemoteAccess('workspace/create') : true;
        const canCreateSession = typeof useRemoteAccess === 'function' ? useRemoteAccess('session/create') : true;

        const onClick = useCallback(async () => {
          if (busy) return;
          setBusy(true);
          try {
            await actions.runNewTriProject();
          } catch (err) {
            const msg = err instanceof Error ? err.message : String(err);
            // Error toast is already handled inside startBootstrap; catch workspace/session errors here.
            console.warn('[tri-bridge-bootstrap] new tri project failed:', msg);
          } finally {
            setBusy(false);
          }
        }, [busy]);

        if (!isLocalDesktopHost() || !canCreateWorkspace || !canCreateSession) {
          return children;
        }

        const label = '新增三端项目（DSH + Codex + AGY）';
        return h(
          Fragment,
          null,
          children,
          h(
            'button',
            {
              type: 'button',
              className: wide ? 'tbb-btn tbb-wide' : 'tbb-btn',
              'data-tri-bridge-new-project': 'true',
              title: label,
              'aria-label': label,
              disabled: busy,
              onClick,
            },
            h(TriMeshIcon, { size: wide ? 14 : 18, spinning: busy }),
            wide ? h('span', null, busy ? '同步中' : '三端') : null,
          ),
        );
      };
    }

    function apply(ctx) {
      const actions = createActions(ctx);

      ctx.slots.inject('contextMenu.icon', () =>
        ctx.slots.register({ name: 'contextMenu.icon', key: ICON_KEY }, () => h(TriMeshIcon, { size: 15 })),
      );

      const SidebarAction = makeSidebarAction(actions);
      ctx.slots.inject('sidebar.session.action', () =>
        ctx.slots.register(
          {
            name: 'sidebar.session.action',
            id: 'tri-bridge-bootstrap.new-project',
            order: 200,
          },
          SidebarAction,
        ),
      );

      ctx.effect(
        () =>
          ctx.contextMenus.register({
            id: 'tri-bridge-bootstrap.workspace',
            target: 'workspace',
            order: 480,
            resolve: (target) => {
              if (!isLocalDesktopHost()) return [];
              const canSession = ctx.remoteAccess
                ?.source?.('workspace', target.workspaceId, 'session/create')
                ?.getSnapshot?.();
              if (canSession === false) return [];
              return [
                {
                  id: 'new-tri-session',
                  label: '新建三端联调会话',
                  icon: { key: ICON_KEY },
                  separatorBefore: true,
                  failureLabel: '创建三端联调会话失败',
                  run: () => actions.runNewTriSession(target),
                },
                {
                  id: 'new-tri-project',
                  label: '新增三端项目…',
                  icon: { key: ICON_KEY },
                  failureLabel: '新增三端项目失败',
                  run: () => actions.runNewTriProject(),
                },
              ];
            },
          }),
        'tri-bridge-bootstrap: workspace menu',
      );

      const sessionMenuResolve = (target) => {
        if (!isLocalDesktopHost()) return [];
        return [
          {
            id: 'bind-tri',
            label: '补齐并绑定 Codex + AGY',
            icon: { key: ICON_KEY },
            separatorBefore: true,
            failureLabel: '补齐并绑定 Codex + AGY 失败',
            run: () => actions.runBindExistingSession(target),
          },
        ];
      };

      ctx.effect(
        () =>
          ctx.contextMenus.register({
            id: 'tri-bridge-bootstrap.session',
            target: 'session',
            order: 480,
            resolve: sessionMenuResolve,
          }),
        'tri-bridge-bootstrap: session menu',
      );

      ctx.effect(
        () =>
          ctx.contextMenus.register({
            id: 'tri-bridge-bootstrap.sessionHeader',
            target: 'sessionHeader',
            order: 480,
            resolve: sessionMenuResolve,
          }),
        'tri-bridge-bootstrap: session header menu',
      );
    }

    return {
      name: 'tri-bridge-bootstrap',
      isPlugin: true,
      inject: ['contextMenus', 'slots', 'workspaces', 'sessions', 'uiWorkspace', 'remoteAccess'],
      apply,
      isLocalDesktopHost,
      formatSuccessMessage,
    };
  },
});
