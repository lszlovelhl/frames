import { useCallback, useEffect, useState } from "react";
import { api, type PlatformStatus } from "../api";

const STATUS_META: Record<PlatformStatus["status"], { label: string; cls: string }> = {
  none: { label: "未配置", cls: "bg-zinc-500/15 text-[var(--text-2)]" },
  imported: { label: "已导入待验证", cls: "bg-[var(--accent)]/10 text-sky-300" },
  valid: { label: "登录有效", cls: "bg-emerald-400/10 text-emerald-300" },
  expired: { label: "已过期 · 请重新登录", cls: "bg-rose-400/10 text-rose-300" },
};

function fmt(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")} ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

export default function AccountsView() {
  const [items, setItems] = useState<PlatformStatus[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const [editing, setEditing] = useState<PlatformStatus | null>(null);
  const [cookiesText, setCookiesText] = useState("");
  
  // 扫码登录状态
  const [qrLogin, setQrLogin] = useState<{
    platform: PlatformStatus;
    sessionId: string;
    qrImage: string;
    status: string;
    phase?: string;
    hint?: string;
    verifyKind?: string | null;
    headed?: boolean;
  } | null>(null);
  const [escalating, setEscalating] = useState(false);
  // 手动登录（持久窗口）：扫码→确认→辅助验证→记住登录 全在人手里
  const [manual, setManual] = useState<{
    sessionId: string;
    platform: PlatformStatus;
    status: string;
    message: string;
    saved: boolean;
    closed?: boolean;
  } | null>(null);
  const [verifyCode, setVerifyCode] = useState("");

  // 多账号：每个平台的账号列表
  type AccountRow = { id: string; label: string; has_cookie: boolean; last_used_at: string | null };
  type AccountBook = { strategy: "rotate" | "manual"; active: string | null; accounts: AccountRow[] };
  const [accounts, setAccounts] = useState<Record<string, AccountBook>>({});
  const [newAccount, setNewAccount] = useState<{ platform: PlatformStatus; label: string } | null>(null);

  const load = useCallback(async () => {
    try {
      setError("");
      const list = await api.listPlatforms();
      setItems(list);
      const books = await Promise.all(
        list.map(async (p) => {
          try {
            const book = await api.listAccounts(p.platform);
            return [p.platform, { strategy: book.strategy, active: book.active, accounts: book.accounts }] as const;
          } catch {
            return [p.platform, { strategy: "manual" as const, active: null, accounts: [] }] as const;
          }
        }),
      );
      setAccounts(Object.fromEntries(books));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  async function run<T>(key: string, fn: () => Promise<T>, after?: () => Promise<void>): Promise<void> {
    setBusy(key);
    try {
      await fn();
      if (after) await after();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  }

  function openImport(p: PlatformStatus) {
    setEditing(p);
    setCookiesText("");
    setError("");
  }

  async function saveCookies() {
    if (!editing) return;
    await run(`save:${editing.platform}`, () => api.savePlatformCookies(editing.platform, cookiesText));
    setEditing(null);
    await load();
  }

  async function openLogin(p: PlatformStatus) {
    try {
      const u = await api.platformLoginUrl(p.platform);
      window.open(u.login_url, "_blank");
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  // 手动登录：持久窗口，人把辅助验证走完
  async function startManualLogin(p: PlatformStatus, accountId?: string) {
    setError("");
    try {
      const target = accountId ?? accounts[p.platform]?.active ?? undefined;
      const r = await api.startManualLogin(p.platform, target);
      if (!r.ok) {
        setError(r.message || "打开窗口失败");
        return;
      }
      setManual({ sessionId: r.session_id, platform: p, status: "waiting", message: r.message, saved: false });
      pollManualLogin(r.session_id);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  async function pollManualLogin(sessionId: string) {
    const interval = setInterval(async () => {
      try {
        const st = await api.getManualLoginStatus(sessionId);
        setManual((prev) => {
          if (!prev || prev.sessionId !== sessionId) {
            clearInterval(interval);
            return prev;
          }
          return {
            ...prev,
            status: st.status,
            message: st.message,
            saved: st.saved,
            closed: st.closed,
          };
        });
        // 保存成功（窗口会被后端自动关掉）或超时/出错都停轮询
        if (st.saved || st.closed || st.status === "expired" || st.status === "error") {
          clearInterval(interval);
          if (st.saved) await load();
        }
      } catch {
        clearInterval(interval);
      }
    }, 2000);
  }

  // 新建一个空账号，接着让它成为当前账号
  async function createAccount() {
    if (!newAccount) return;
    const p = newAccount.platform;
    const label = newAccount.label.trim();
    setNewAccount(null);
    setBusy(`acc:${p.platform}`);
    try {
      await api.createAccount(p.platform, label || undefined);
      await load();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  }

  // 扫码登录
  async function startQrLogin(p: PlatformStatus, headed = false) {
    setError("");
    try {
      const result = await api.startQrLogin(
        p.platform,
        headed,
        accounts[p.platform]?.active ?? undefined,
      );
      // headed 默认 true：本机会弹出一个 Chrome 窗口，辅助验证要在那个窗口里做
      setQrLogin({
        platform: p,
        sessionId: result.session_id,
        qrImage: result.qr_image ?? "",
        status: result.status,
        phase: result.phase ?? "qr",
        hint: result.hint ?? "",
        verifyKind: result.verify_kind ?? null,
        headed: result.headed ?? headed,
      });
      // 启动轮询
      pollQrLogin(result.session_id);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  async function pollQrLogin(sessionId: string) {
    const interval = setInterval(async () => {
      try {
        const status = await api.getQrLoginStatus(sessionId);
        setQrLogin((prev) => {
          if (!prev || prev.sessionId !== sessionId) {
            clearInterval(interval);
            return prev;
          }
          return {
            ...prev,
            status: status.status,
            phase: status.phase ?? prev.phase,
            hint: status.hint ?? prev.hint,
            verifyKind: status.verify_kind ?? prev.verifyKind,
            headed: status.headed ?? prev.headed,
            qrImage: status.qr_image || prev.qrImage,
          };
        });
        
        // 登录成功或过期，停止轮询
        if (status.status === "success" || status.status === "expired") {
          clearInterval(interval);
          if (status.status === "success") {
            // 登录成功，刷新列表
            await load();
            // 2秒后关闭弹窗
            setTimeout(() => setQrLogin(null), 2000);
          }
        }
      } catch (e) {
        console.error("轮询扫码状态失败", e);
      }
    }, 3000);
  }

  return (
    <div className="mx-auto max-w-4xl px-4 py-6 md:px-8 md:py-10">
      <header className="mb-6">
        <h1 className="text-[22px] font-semibold tracking-tight text-[var(--text-1)]">采集账号</h1>
        <p className="mt-1 text-sm text-[var(--text-3)]">平台登录态集中管理 · 抓取时自动注入 cookie 规避反爬，失效自动提醒</p>
      </header>

      {error && <p className="mb-4 rounded-lg border border-rose-400/20 bg-rose-400/10 px-3 py-2 text-sm text-rose-300">{error}</p>}

      <div className="mb-6 rounded-xl border border-[var(--separator-soft)] bg-[var(--bg-card)] p-4 text-[13px] leading-relaxed text-[var(--text-2)]">
        <div className="mb-1 font-medium text-[var(--text-1)]">登录态如何工作</div>
        需登录平台（抖音、小红书、微信视频号）首次接入：先在浏览器登录该平台 → 用
        <span className="mx-1 font-mono text-[var(--accent-hover)]/90">EditThisCookie / Cookie-Editor</span>
        扩展导出为 Netscape cookies.txt 后粘贴导入。抓取成功自动标记「登录有效」，被平台判定需登录/风控自动标记「已过期」并提示重新导入；超过 90 天未成功使用也会自动过期。小红书与视频号目前无公开稳定取流，登录态仅作反爬准备。
      </div>

      <div className="flex flex-col gap-3">
        {items.map((p) => {
          const meta = STATUS_META[p.status] ?? STATUS_META.none;
          const book = accounts[p.platform];
          const rows = book?.accounts ?? [];
          return (
            <div key={p.platform} className="rounded-xl border border-[var(--separator-soft)] bg-[var(--bg-card)] p-4">
              <div className="flex items-start gap-3">
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-medium text-[var(--text-1)]">{p.label}</span>
                    <span className="font-mono text-[11px] text-[var(--text-3)]">{p.platform}</span>
                    {!p.need_login && (
                      <span className="rounded bg-[var(--bg-hover)] px-1.5 py-0.5 text-[11px] text-[var(--text-3)]">免登录</span>
                    )}
                    {!p.downloadable && (
                      <span className="rounded bg-[var(--bg-hover)] px-1.5 py-0.5 text-[11px] text-[var(--text-3)]">暂不可自动取流</span>
                    )}
                    <span className={`rounded px-2 py-0.5 text-[11px] font-medium ${meta.cls}`}>{meta.label}</span>
                  </div>
                  {p.note && <div className="mt-1 text-xs text-[var(--text-3)]">{p.note}</div>}
                  <div className="mt-1.5 text-[11px] text-[var(--text-3)]">
                    登录态更新 {fmt(p.updated_at)}
                    {p.last_success_at && <> · 最近成功 {fmt(p.last_success_at)}</>}
                    {p.last_fail_at && <> · 最近失败 {fmt(p.last_fail_at)}</>}
                  </div>
                </div>
                <div className="flex shrink-0 flex-col items-end gap-1.5">
                  <div className="flex flex-wrap justify-end gap-1.5">
                    <button
                      onClick={() => openImport(p)}
                      className="rounded-lg bg-[var(--accent-hover)]/15 px-2.5 py-1.5 text-xs font-medium text-[var(--accent-hover)] hover:bg-[var(--accent-hover)]/25 disabled:opacity-50"
                      disabled={busy === `save:${p.platform}`}
                    >
                      {p.has_cookie ? "更新登录态" : "导入登录态"}
                    </button>
                    <button
                      onClick={() => startQrLogin(p)}
                      className="rounded-lg bg-emerald-400/15 px-2.5 py-1.5 text-xs font-medium text-emerald-300 hover:bg-emerald-400/25 disabled:opacity-50"
                      disabled={busy === `qr:${p.platform}`}
                    >
                      📱 扫码登录
                    </button>
                    <button
                      onClick={() => startManualLogin(p)}
                      title="在本机拉起一个常驻 Chrome 窗口，扫码、辅助验证、记住登录都在窗口里做完，登录态自动保存"
                      className="rounded-lg bg-sky-400/15 px-2.5 py-1.5 text-xs font-medium text-sky-300 hover:bg-sky-400/25 disabled:opacity-50"
                      disabled={busy === `manual:${p.platform}`}
                    >
                      🖥 手动登录
                    </button>
                    <button
                      onClick={() => openLogin(p)}
                      className="rounded-lg bg-[var(--bg-hover)] px-2.5 py-1.5 text-xs text-[var(--text-2)] hover:bg-[var(--bg-active)]"
                    >
                      打开登录页
                    </button>
                    <button
                      onClick={() => run(`detect:${p.platform}`, () => api.detectPlatform(p.platform), load)}
                      className="rounded-lg bg-[var(--bg-hover)] px-2.5 py-1.5 text-xs text-[var(--text-2)] hover:bg-[var(--bg-active)] disabled:opacity-50"
                      disabled={busy === `detect:${p.platform}` || !p.has_cookie}
                    >
                      立即检测
                    </button>
                    {p.has_cookie && (
                      <button
                        onClick={() => run(`clear:${p.platform}`, () => api.clearPlatformCookies(p.platform), load)}
                        className="rounded-lg border border-rose-400/30 bg-rose-500/12 px-2.5 py-1.5 text-xs font-medium text-rose-300 transition hover:bg-rose-500/22 hover:text-rose-200 disabled:opacity-50"
                        disabled={busy === `clear:${p.platform}`}
                      >
                        清除
                      </button>
                    )}
                  </div>
                  {busy === `detect:${p.platform}` && <span className="text-[11px] text-[var(--text-3)]">检测中…</span>}
                </div>
              </div>

              <div className="mt-3 flex flex-wrap items-center gap-1.5 border-t border-[var(--separator-soft)] pt-2.5">
                <span className="mr-0.5 text-[11px] text-[var(--text-3)]">账号</span>
                {rows.length === 0 && <span className="text-[11px] text-[var(--text-3)]">还没有账号，登录一次即建</span>}
                {rows.map((a) => {
                  const active = book?.active === a.id;
                  return (
                    <span
                      key={a.id}
                      className={`group inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] transition ${
                        active
                          ? "border-[var(--accent-line)] bg-[var(--accent-soft)] text-[var(--accent-hover)]"
                          : "border-[var(--separator-soft)] bg-[var(--bg-hover)] text-[var(--text-2)]"
                      }`}
                    >
                      <button
                        onClick={() => run(`acc:${p.platform}`, () => api.activateAccount(p.platform, a.id), load)}
                        title={a.has_cookie ? "设为当前采集账号" : "这个账号还没登录过"}
                        className="inline-flex items-center gap-1"
                      >
                        {active && <span className="h-1.5 w-1.5 rounded-full bg-[var(--accent-hover)]" />}
                        {a.label}
                        {!a.has_cookie && <span className="text-[var(--text-3)]">· 未登录</span>}
                      </button>
                      <button
                        onClick={() => startManualLogin(p, a.id)}
                        title="重新登录这个账号"
                        className="text-[var(--text-3)] hover:text-[var(--text-1)]"
                      >
                        ↻
                      </button>
                      <button
                        onClick={() =>
                          run(`acc:${p.platform}`, () => api.deleteAccount(p.platform, a.id), load)
                        }
                        title="删除这个账号"
                        className="text-[var(--text-3)] hover:text-rose-300"
                      >
                        ✕
                      </button>
                    </span>
                  );
                })}
                <button
                  onClick={() => setNewAccount({ platform: p, label: "" })}
                  className="rounded-full border border-dashed border-[var(--separator)] px-2 py-0.5 text-[11px] text-[var(--text-2)] hover:border-[var(--accent-line)] hover:text-[var(--accent-hover)]"
                >
                  + 新增账号
                </button>
                {rows.length > 1 && (
                  <button
                    onClick={() =>
                      run(`acc:${p.platform}`, () =>
                        api.setAccountStrategy(p.platform, book?.strategy === "rotate" ? "manual" : "rotate"),
                        load,
                      )
                    }
                    title="轮替：每次抓取按最久未用挑账号，降低单账号风控；固定：一直用当前账号"
                    className={`ml-1 rounded-full px-2 py-0.5 text-[11px] transition ${
                      book?.strategy === "rotate"
                        ? "bg-emerald-400/15 text-emerald-300"
                        : "bg-[var(--bg-hover)] text-[var(--text-3)]"
                    }`}
                  >
                    {book?.strategy === "rotate" ? "轮替使用" : "固定账号"}
                  </button>
                )}
              </div>
            </div>
          );
        })}
      </div>

      {/* 新增账号弹窗 */}
      {newAccount && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
          <div className="w-full max-w-sm rounded-2xl border border-[var(--separator-soft)] bg-[var(--bg-elevated)] p-5">
            <h3 className="text-base font-medium text-[var(--text-1)]">新增 {newAccount.platform.label} 账号</h3>
            <p className="mt-1 text-xs leading-relaxed text-[var(--text-3)]">
              取个好认的名字（例如「主号」「测试号」）。建好后点该账号的 ↻ 或平台上的「手动登录」，登录态就写进这个账号。
            </p>
            <input
              autoFocus
              value={newAccount.label}
              onChange={(e) => setNewAccount({ ...newAccount, label: e.target.value })}
              onKeyDown={(e) => {
                if (e.key === "Enter") void createAccount();
              }}
              placeholder="账号名称"
              className="mt-3 w-full rounded-lg border border-[var(--separator-soft)] bg-[var(--bg-card-hi)] px-3 py-2 text-sm text-[var(--text-1)] outline-none focus:border-[var(--accent-line)]"
            />
            <div className="mt-4 flex justify-end gap-2">
              <button
                onClick={() => setNewAccount(null)}
                className="rounded-lg bg-[var(--bg-hover)] px-3 py-1.5 text-xs text-[var(--text-2)] hover:bg-[var(--bg-active)]"
              >
                取消
              </button>
              <button
                onClick={() => void createAccount()}
                disabled={busy === `acc:${newAccount.platform.platform}`}
                className="rounded-lg bg-[var(--accent)] px-3 py-1.5 text-xs font-medium text-white hover:bg-[var(--accent-deep)] disabled:opacity-50"
              >
                建账号
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 导入弹窗 */}
      {editing && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-[var(--bg-base)] p-6" onClick={() => setEditing(null)}>
          <div className="w-full max-w-xl rounded-xl border border-[var(--separator-soft)] bg-[#171a20] p-5" onClick={(e) => e.stopPropagation()}>
            <div className="mb-1 flex items-center justify-between">
              <h3 className="text-base font-medium text-[var(--text-1)]">导入 {editing.label} 登录态</h3>
              <button onClick={() => setEditing(null)} className="text-[var(--text-3)] hover:text-[var(--text-2)]">✕</button>
            </div>
            <p className="mb-3 text-xs leading-relaxed text-[var(--text-3)]">
              在 Chrome 中安装 <span className="font-mono text-[var(--accent-hover)]/90">Cookie-Editor</span>，登录{editing.label}后打开扩展 →
              Export → 选择 <span className="font-mono text-[var(--accent-hover)]/90">Header String / Netscape</span> 格式导出，把内容整段粘贴到下方。
            </p>
            <textarea
              value={cookiesText}
              onChange={(e) => setCookiesText(e.target.value)}
              rows={10}
              spellCheck={false}
              placeholder={"# Netscape HTTP Cookie File\n.douyin.com\tTRUE\t/\tTRUE\t...\tsessionid\txxx"}
              className="w-full resize-y rounded-lg border border-[var(--separator-soft)] bg-black/30 p-3 font-mono text-[11px] leading-relaxed text-[var(--text-2)] outline-none placeholder:text-[var(--text-3)] focus:border-text-[var(--accent-hover)]/40"
            />
            <div className="mt-3 flex justify-end gap-2">
              <button onClick={() => setEditing(null)} className="rounded-lg bg-[var(--bg-hover)] px-3 py-1.5 text-xs text-[var(--text-2)] hover:bg-[var(--bg-active)]">
                取消
              </button>
              <button
                onClick={saveCookies}
                disabled={!cookiesText.trim() || busy === `save:${editing.platform}`}
                className="rounded-lg bg-[var(--accent-hover)] px-3 py-1.5 text-xs font-semibold text-black hover:bg-text-[var(--accent-hover)] disabled:opacity-50"
              >
                保存登录态
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 手动登录弹窗（持久窗口） */}
      {manual && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
          <div className="w-full max-w-md rounded-2xl border border-[var(--separator-soft)] bg-[var(--bg-elevated)] p-5">
            <h3 className="text-base font-medium text-[var(--text-1)]">手动登录 {manual.platform.label}</h3>
            <p className="mt-1 text-xs text-[var(--text-3)]">
              本机已弹出一个 Chrome 窗口，按下面顺序走完，登进去就自动保存登录态。
            </p>
            <ol className="mt-4 space-y-2 text-xs leading-relaxed text-[var(--text-2)]">
              <li>1. 用手机 App 扫窗口里的二维码</li>
              <li>2. 手机上点「确认登录」</li>
              <li>3. 窗口里弹出辅助验证时，拖滑块或填短信码（这一步只能人手做）</li>
              <li>4. 弹「是否记住登录」选「是」</li>
            </ol>
            <div className={`mt-4 rounded-lg px-3 py-2 text-xs ${
              manual.saved
                ? "bg-emerald-400/10 text-emerald-300"
                : manual.status === "expired" || manual.status === "error"
                ? "bg-rose-400/10 text-rose-300"
                : "bg-[var(--bg-hover)] text-[var(--text-2)]"
            }`}>
              {manual.saved ? "✅ 登录态已保存" : manual.message || "等待窗口登录…"}
            </div>
            <div className="mt-4 flex justify-end gap-2">
              <button
                onClick={async () => {
                  if (!manual) return;
                  try {
                    await api.closeManualLogin(manual.sessionId);
                  } catch {
                    /* 关窗口失败不影响 */
                  }
                  setManual(null);
                }}
                className="rounded-lg bg-[var(--bg-hover)] px-3 py-1.5 text-xs text-[var(--text-2)] hover:bg-[var(--bg-active)]"
              >
                {manual.saved ? "看看列表" : "关闭窗口"}
              </button>
              <button
                onClick={async () => {
                  if (!manual) return;
                  try {
                    const r = await api.saveManualLogin(manual.sessionId);
                    setManual((prev) =>
                      prev ? { ...prev, saved: r.ok, message: r.message, status: r.ok ? "success" : prev.status } : prev
                    );
                    if (r.ok) {
                      await load();
                      await api.closeManualLogin(manual.sessionId).catch(() => undefined);
                    }
                  } catch (e) {
                    setError(e instanceof Error ? e.message : String(e));
                  }
                }}
                className="rounded-lg bg-[var(--accent-hover)] px-3 py-1.5 text-xs font-medium text-black hover:opacity-90"
              >
                我已登录，立即保存
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 扫码登录弹窗 */}
      {qrLogin && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-[var(--bg-base)] p-6" onClick={() => setQrLogin(null)}>
          <div className="w-full max-w-sm rounded-xl border border-[var(--separator-soft)] bg-[#171a20] p-5" onClick={(e) => e.stopPropagation()}>
            <div className="mb-1 flex items-center justify-between">
              <h3 className="text-base font-medium text-[var(--text-1)]">扫码登录 {qrLogin.platform.label}</h3>
              <button onClick={() => setQrLogin(null)} className="text-[var(--text-3)] hover:text-[var(--text-2)]">✕</button>
            </div>
            <p className="mb-4 text-xs text-[var(--text-3)]">
              打开{qrLogin.platform.label}手机App → 扫一扫，即可自动登录
            </p>
            
            <div className="flex justify-center py-4">
              {(qrLogin.phase === "qr" || qrLogin.phase === "scanned") && (
                <div className="text-center">
                  {qrLogin.qrImage && (
                    <img src={qrLogin.qrImage} alt="登录二维码" className="mx-auto h-48 w-48 rounded-lg border border-[var(--separator-soft)]" />
                  )}
                  <p className="mt-3 text-xs text-[var(--text-3)]">
                    {qrLogin.phase === "scanned" ? "📱 已扫码，请在手机上点「确认登录」" : qrLogin.hint || "请使用手机扫码"}
                  </p>
                </div>
              )}

              {qrLogin.phase === "verify" && (
                <div className="w-full text-center">
                  {qrLogin.qrImage && (
                    <img src={qrLogin.qrImage} alt="辅助验证" className="mx-auto max-h-56 rounded-lg border border-[var(--separator-soft)]" />
                  )}
                  <p className="mt-3 text-xs text-[var(--accent-hover)]">{qrLogin.hint || "需要完成辅助验证"}</p>
                  {qrLogin.verifyKind === "sms" ? (
                    <div className="mt-3 flex justify-center gap-2">
                      <input
                        type="text"
                        value={verifyCode}
                        onChange={(e) => setVerifyCode(e.target.value)}
                        placeholder="输入6位验证码"
                        className="w-32 rounded-lg border border-[var(--separator-soft)] bg-black/30 px-3 py-1.5 text-sm text-[var(--text-1)] outline-none focus:border-text-[var(--accent-hover)]/40"
                        maxLength={6}
                      />
                      <button
                        onClick={async () => {
                          if (!verifyCode.trim() || !qrLogin) return;
                          try {
                            await fetch(`/api/collection/qr-login/submit-code/${qrLogin.sessionId}`, {
                              method: "POST",
                              headers: { "Content-Type": "application/json" },
                              body: JSON.stringify({ code: verifyCode.trim() }),
                            });
                            setVerifyCode("");
                          } catch (e) {
                            console.error("提交验证码失败", e);
                          }
                        }}
                        className="rounded-lg bg-[var(--accent-hover)] px-3 py-1.5 text-xs font-medium text-black hover:bg-text-[var(--accent-hover)]"
                      >
                        提交
                      </button>
                    </div>
                  ) : (
                    <div className="mt-3 space-y-2">
                      <p className="text-[11px] leading-relaxed text-[var(--text-3)]">
                        {qrLogin.headed
                          ? "请在刚刚弹出的 Chrome 窗口里完成验证（拖动滑块 / 收短信），这里会自动变成登录成功。"
                          : "无头模式点不了滑块。点下面的按钮，用本机窗口把这一步走完。"}
                      </p>
                      {!qrLogin.headed && (
                        <button
                          disabled={escalating}
                          onClick={async () => {
                            if (!qrLogin) return;
                            setEscalating(true);
                            try {
                              const r = await api.escalateQrLogin(qrLogin.sessionId);
                              if (!r.ok) setError(r.message);
                              else setQrLogin((prev) => (prev ? { ...prev, headed: true } : prev));
                            } catch (e) {
                              setError(e instanceof Error ? e.message : String(e));
                            } finally {
                              setEscalating(false);
                            }
                          }}
                          className="rounded-lg bg-[var(--accent-hover)] px-3 py-1.5 text-xs font-medium text-black disabled:opacity-50"
                        >
                          {escalating ? "正在打开窗口…" : "在有头窗口里继续验证"}
                        </button>
                      )}
                    </div>
                  )}
                </div>
              )}

              {qrLogin.phase === "success" && (
                <div className="py-8 text-center">
                  <div className="mb-2 text-4xl">✅</div>
                  <p className="text-sm text-emerald-300">登录成功！</p>
                  {qrLogin.hint && <p className="mt-1 text-xs text-[var(--text-3)]">{qrLogin.hint}</p>}
                </div>
              )}
              {qrLogin.phase === "expired" && (
                <div className="py-8 text-center">
                  <div className="mb-2 text-4xl">⏰</div>
                  <p className="text-sm text-rose-300">登录超时或二维码已过期，请关闭后重新发起</p>
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
