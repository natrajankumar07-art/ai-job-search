import { useCallback, useEffect, useState, type FormEvent, type ReactNode } from 'react';
import { Bot, BriefcaseBusiness, CheckCheck, ClipboardList, LayoutDashboard, Search, ScrollText, ShieldCheck, Sparkles, UserCircle, UserRound, type LucideIcon } from 'lucide-react';
import { API_ROOT, ApiError, clearCsrfToken, refreshCsrf, request } from '../lib/api';

type Tab = 'Overview' | 'Live AI Agent' | 'Profile and preferences' | 'Synthetic agent demo' | 'Approvals' | 'Applications' | 'Audit history' | 'Account';
type AnyRecord = Record<string, any>;
const tabs: Tab[] = ['Overview', 'Live AI Agent', 'Profile and preferences', 'Synthetic agent demo', 'Approvals', 'Applications', 'Audit history', 'Account'];
const tabIcons: Record<Tab, LucideIcon> = { Overview: LayoutDashboard, 'Live AI Agent': BriefcaseBusiness, 'Profile and preferences': UserRound, 'Synthetic agent demo': Bot, Approvals: CheckCheck, Applications: ClipboardList, 'Audit history': ScrollText, Account: UserCircle };
const statuses = ['drafted', 'applied', 'interview', 'offer', 'hired', 'rejected', 'no_response', 'offer_declined', 'withdrawn'];
const emptyData = { headline: '', summary: '', years: '', experience: '', skills: '', education: '', target_roles: '', locations: '', employment_types: '', work_authorization: '', objectives: '', deal_breakers: '' };
const profileFields: [string, string, number][] = [
  ['headline', 'Headline', 0], ['summary', 'Summary', 3], ['years', 'Years of experience', 0], ['target_roles', 'Target roles (one per line)', 3],
  ['skills', 'Skills (one per line)', 5], ['experience', 'Experience', 5], ['education', 'Education', 2], ['locations', 'Preferred locations (one per line)', 2],
  ['employment_types', 'Employment types (one per line)', 2], ['work_authorization', 'Work authorization', 2],
  ['deal_breakers', 'Deal-breakers (one per line). These rule jobs out', 3], ['objectives', 'Career goals', 2],
];
function statusLabel(value: unknown): string { const label = String(value ?? '').replaceAll('_', ' '); return label.charAt(0).toUpperCase() + label.slice(1); }
const inputClass = 'form-control';
const buttonClass = 'button-secondary';
const primaryClass = 'button-primary';

function text(value: unknown): string {
  if (value == null) return '—';
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') return String(value);
  if (Array.isArray(value) && value.every(item => typeof item !== 'object')) return value.length ? value.join(', ') : 'none';
  return JSON.stringify(value) ?? String(value);
}
function when(value: unknown): string {
  const date = new Date(String(value ?? ''));
  return Number.isNaN(date.getTime()) ? '—' : date.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
}
function splitList(value: string): string[] { return value.split(/\n|,/).map(item => item.trim()).filter(Boolean); }
function failure(e: unknown): string { return e instanceof Error ? e.message : 'Request failed.'; }
// Entries with their own structure (a list of jobs, say) cannot be edited as text without damaging them.
function readable(value: any): string { return Array.isArray(value) ? value.map(readable).join('\n') : typeof value === 'object' && value ? Object.values(value).filter(Boolean).map(readable).join(' · ') : String(value ?? ''); }
function structured(value: unknown): boolean { return typeof value === 'object' && value !== null && !(Array.isArray(value) && value.every(item => typeof item === 'string')); }
const listKeys = ['skills', 'target_roles', 'locations', 'employment_types', 'deal_breakers'];
// List fields stay plain text while they are edited; they become lists again on save.
function toForm(data: AnyRecord): AnyRecord {
  const form: AnyRecord = { ...emptyData, ...data };
  for (const key of Object.keys(emptyData)) if (Array.isArray(form[key]) && !structured(form[key])) form[key] = form[key].join('\n');
  return form;
}
function fromForm(form: AnyRecord, saved: AnyRecord): AnyRecord {
  const data: AnyRecord = { ...form, years: form.years === '' || form.years == null ? null : Number(form.years) };
  for (const key of Object.keys(emptyData)) if (!structured(form[key]) && (listKeys.includes(key) || Array.isArray(saved[key]))) data[key] = (listKeys.includes(key) ? splitList(String(form[key] ?? '')) : String(form[key] ?? '').split('\n').filter(line => line.trim()));
  return data;
}
function Field({ label, children }: { label: string; children: ReactNode }) {
  return <label className="form-label block">{label}<span className="mt-2 block">{children}</span></label>;
}
function Message({ children, error = false }: { children: ReactNode; error?: boolean }) {
  return <p role={error ? 'alert' : 'status'} aria-live={error ? 'assertive' : 'polite'} className={`rounded-lg border px-4 py-3 text-sm leading-6 ${error ? 'border-destructive/30 bg-destructive/5 text-destructive' : 'border-border bg-muted/60 text-muted-foreground'}`}>{children}</p>;
}
function Panel({ title, loading, error, retry, children }: { title: string; loading: boolean; error: string; retry: () => void; children?: ReactNode }) {
  return <section className="surface-card p-5 sm:p-7" aria-labelledby="workspace-panel-title">
    <div className="mb-5 flex flex-wrap items-center justify-between gap-3"><h2 id="workspace-panel-title" className="text-xl font-semibold">{title}</h2>{loading && <span role="status" className="text-sm text-muted-foreground">Loading…</span>}</div>
    {error ? <div className="space-y-3"><Message error>{error}</Message><button type="button" className={buttonClass} disabled={loading} onClick={retry}>Retry</button></div> : children}
  </section>;
}
function ErrorLine({ error }: { error: string }) { return error ? <Message error>{error}</Message> : null; }
function ListRows({ items, empty, render }: { items: any[]; empty: string; render: (item: any, index: number) => ReactNode }) {
  if (!items.length) return <p className="rounded-lg border border-dashed border-border p-5 text-sm text-muted-foreground">{empty}</p>;
  return <div className="space-y-3">{items.map(render)}</div>;
}

export default function Workspace() {
  const [tab, setTab] = useState<Tab>('Overview');
  const [ready, setReady] = useState(false);
  const [bootError, setBootError] = useState('');
  const [user, setUser] = useState<AnyRecord | null>(null);
  const [organizationId, setOrganizationId] = useState('');
  const [organizationName, setOrganizationName] = useState('');
  const [memberships, setMemberships] = useState<AnyRecord[]>([]);
  const [authMode, setAuthMode] = useState<'login' | 'register'>('login');
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const [retryTask, setRetryTask] = useState<(() => Promise<unknown>) | null>(null);
  const [signInEmail, setSignInEmail] = useState('');
  const [registerName, setRegisterName] = useState('');
  const [registerEmail, setRegisterEmail] = useState('');
  const [registerPassword, setRegisterPassword] = useState('');

  const [profiles, setProfiles] = useState<AnyRecord[]>([]);
  const [profile, setProfile] = useState<AnyRecord | null>(null);
  const [profileData, setProfileData] = useState<AnyRecord>({ ...emptyData });
  const [profileName, setProfileName] = useState('');
  const [profileBusy, setProfileBusy] = useState(false);

  const [goal, setGoal] = useState('');
  const [q, setQ] = useState('');
  const [location, setLocation] = useState('');
  const [employmentType, setEmploymentType] = useState('');
  const [agentResult, setAgentResult] = useState<AnyRecord | null>(null);
  const [agentBusy, setAgentBusy] = useState(false);
  const [decisionTexts, setDecisionTexts] = useState<Record<string, string>>({});

  const [approvals, setApprovals] = useState<AnyRecord[]>([]);
  const [applications, setApplications] = useState<AnyRecord[]>([]);
  const [board, setBoard] = useState<AnyRecord | null>(null);
  const [overviewRecent, setOverviewRecent] = useState<AnyRecord[]>([]);
  const [overviewUsesDecisions, setOverviewUsesDecisions] = useState(false);
  const [auditPermissionDenied, setAuditPermissionDenied] = useState(false);
  const [applicationId, setApplicationId] = useState('');
  const [applicationEvents, setApplicationEvents] = useState<AnyRecord[]>([]);
  const [eventBusy, setEventBusy] = useState(false);
  const [eventType, setEventType] = useState<'status_change' | 'note'>('note');
  const [toStatus, setToStatus] = useState('drafted');
  const [eventNote, setEventNote] = useState('');
  const [auditEvents, setAuditEvents] = useState<AnyRecord[]>([]);
  const [auditVerify, setAuditVerify] = useState<AnyRecord | null>(null);
  const [account, setAccount] = useState<AnyRecord | null>(null);
  const [loaded, setLoaded] = useState<Record<string, boolean>>({});
  const [sectionLoading, setSectionLoading] = useState(false);

  const goToSignIn = useCallback((message = 'Your session has ended. Please sign in again.') => {
    setUser(null); setOrganizationId(''); setOrganizationName(''); setAccount(null); setLoaded({}); setTab('Overview'); clearCsrfToken();
    setNotice(message); setError('');
  }, []);

  useEffect(() => {
    if (!API_ROOT) return;
    let active = true;
    (async () => {
      try {
        try { await refreshCsrf(); }
        catch (e) { if (e instanceof ApiError && e.status === 401) return; throw e; } // not signed in: show the sign-in form
        if (!active) return;
        try {
          const orgs = await request<{ items: AnyRecord[] }>('/auth/organizations');
          const first = orgs.items?.[0];
          setMemberships(orgs.items ?? []);
          if (first?.organization_id) {
            const me = await request<AnyRecord>('/me', { orgId: String(first.organization_id) });
            if (me) { setUser(me); setOrganizationId(String(first.organization_id)); setOrganizationName(text(first.organization_name)); }
          }
        } catch (e) {
          if (e instanceof ApiError && e.status !== 401) setBootError(e.message);
        }
      } catch (e) { if (active) setBootError(e instanceof Error ? e.message : 'Unable to connect to the secure API.'); }
      finally { if (active) setReady(true); }
    })();
    return () => { active = false; };
  }, []);

  const loadTab = useCallback(async (name: Tab, force = false) => {
    if (!user || !organizationId || (loaded[name] && !force)) return;
    if (name === 'Live AI Agent') return; // JobsPanel loads its own data
    setSectionLoading(true); setError(''); setRetryTask(() => () => loadTab(name, true));
    try {
      if (name === 'Overview') {
        const [p, a, d, b] = await Promise.all([
          request<{ items: AnyRecord[] }>('/candidate-profiles', { orgId: organizationId }), request<{ items: AnyRecord[] }>('/applications', { orgId: organizationId }),
          request<{ items: AnyRecord[] }>('/agent/decisions', { orgId: organizationId }),
          request<AnyRecord>('/dashboard', { orgId: organizationId }),
        ]);
        setBoard(b);
        setProfiles(p.items ?? []); setApplications(a.items ?? []); setApprovals(d.items ?? []);
        try {
          const audit = await request<{ items: AnyRecord[] }>('/audit-events?limit=100', { orgId: organizationId });
          setOverviewRecent(audit.items ?? []); setOverviewUsesDecisions(false);
        } catch (auditError) {
          if (auditError instanceof ApiError && auditError.status === 403) { setOverviewRecent(d.items ?? []); setOverviewUsesDecisions(true); }
          else throw auditError;
        }
      } else if (name === 'Profile and preferences') {
        const p = await request<{ items: AnyRecord[] }>('/candidate-profiles', { orgId: organizationId });
        // An organization can hold several people's profiles. This form edits only the signed-in person's own.
        const mine = (p.items ?? []).filter(item => item.created_by === user.user_id);
        setProfiles(mine);
        if (mine.length) {
          const selected = mine[0];
          const detail = await request<AnyRecord>(`/candidate-profiles/${encodeURIComponent(selected.id)}`, { orgId: organizationId });
          setProfile(detail); setProfileName(detail.display_name ?? ''); setProfileData(toForm(detail.data ?? {}));
        } else { setProfile(null); setProfileData({ ...emptyData }); setProfileName(''); }
      } else if (name === 'Approvals') {
        const d = await request<{ items: AnyRecord[] }>('/agent/decisions', { orgId: organizationId }); setApprovals(d.items ?? []);
      } else if (name === 'Applications') {
        const a = await request<{ items: AnyRecord[] }>('/applications', { orgId: organizationId }); setApplications(a.items ?? []);
        setApplicationEvents([]); setApplicationId('');
      } else if (name === 'Audit history') {
        setAuditPermissionDenied(false);
        const a = await request<{ items: AnyRecord[] }>('/audit-events?limit=100', { orgId: organizationId }); setAuditEvents(a.items ?? []);
      } else if (name === 'Account') {
        const me = await request<AnyRecord>('/me', { orgId: organizationId }); setAccount(me);
      }
      setLoaded(prev => ({ ...prev, [name]: true }));
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) goToSignIn();
      else if (name === 'Audit history' && e instanceof ApiError && e.status === 403) {
        setAuditPermissionDenied(true); setAuditEvents([]); setLoaded(prev => ({ ...prev, [name]: true }));
      } else setError(e instanceof Error ? e.message : 'Unable to load this section.');
    } finally { setSectionLoading(false); }
  }, [user, organizationId, loaded, goToSignIn]);

  useEffect(() => { if (user) void loadTab(tab); }, [user, tab, loadTab]);

  async function withApiError<T>(task: () => Promise<T>): Promise<T | undefined> {
    setRetryTask(() => task);
    try { setError(''); setNotice(''); return await task(); }
    catch (e) {
      if (e instanceof ApiError && e.status === 401) goToSignIn();
      else setError(e instanceof Error ? e.message : 'Request failed.');
      return undefined;
    }
  }

  async function handleLogin(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const password = String(new FormData(event.currentTarget).get('password') ?? '');
    setBusy(true); setError(''); setNotice('');
    try {
      const result = await request<{ user_id: string; organizations: AnyRecord[] }>('/auth/login', { method: 'POST', body: { email: signInEmail, password } });
      await refreshCsrf();
      const organizations = await request<{ items: AnyRecord[] }>('/auth/organizations');
      setMemberships(organizations.items ?? []);
      const selectedOrganization = organizations.items?.[0] ?? result.organizations?.[0];
      if (!selectedOrganization?.organization_id) throw new Error('No organization is available for this account.');
      const selectedId = String(selectedOrganization.organization_id);
      setOrganizationId(selectedId);
      setOrganizationName(text(selectedOrganization.organization_name));
      const me = await request<AnyRecord>('/me', { orgId: selectedId });
      setUser(me ?? { user_id: result.user_id }); setLoaded({}); setTab('Overview');
    } catch (e) { if (e instanceof ApiError && e.status === 401) setError(e.message); else setError(e instanceof Error ? e.message : 'Sign in failed.'); }
    finally { setBusy(false); }
  }

  async function handleRegister(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setBusy(true); setError(''); setNotice('');
    try {
      await request('/auth/register', { method: 'POST', body: { display_name: registerName, email: registerEmail, password: registerPassword } });
      setNotice('Registration request accepted.');
    } catch (e) {
      if (e instanceof ApiError && e.code === 'registration_unavailable') setError('Registration is not open yet');
      else setError(e instanceof Error ? e.message : 'Registration failed.');
    } finally { setBusy(false); }
  }

  // Another organization is another tenant: drop everything loaded for the previous one.
  function switchOrganization(id: string) {
    const chosen = memberships.find(m => m.organization_id === id);
    if (!chosen) return;
    setOrganizationId(id); setOrganizationName(text(chosen.organization_name)); setLoaded({}); setTab('Overview'); setNotice(''); setError('');
    setBoard(null); setProfiles([]); setProfile(null); setProfileData({ ...emptyData }); setProfileName(''); setAgentResult(null); setDecisionTexts({});
    setApprovals([]); setApplications([]); setApplicationId(''); setApplicationEvents([]); setOverviewRecent([]); setAuditEvents([]); setAuditVerify(null); setAccount(null);
  }

  async function signOut() {
    setBusy(true);
    try { await request('/auth/logout', { method: 'POST' }); goToSignIn('You have signed out.'); }
    catch (e) { if (e instanceof ApiError && e.status === 401) goToSignIn('You have signed out.'); else setError(e instanceof Error ? e.message : 'Sign out failed.'); }
    finally { setBusy(false); }
  }

  async function loadProfile(id: string) {
    setProfileBusy(true); setError('');
    const detail = await withApiError(() => request<AnyRecord>(`/candidate-profiles/${encodeURIComponent(id)}`, { orgId: organizationId }));
    if (detail) { setProfile(detail); setProfileName(detail.display_name ?? ''); setProfileData(toForm(detail.data ?? {})); }
    setProfileBusy(false);
  }
  async function saveProfile(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setProfileBusy(true); setError('');
    const body = { display_name: profileName, data: { ...(profile?.data ?? {}), ...fromForm(profileData, profile?.data ?? {}) } };
    const result = await withApiError(() => profile
      ? request<AnyRecord>(`/candidate-profiles/${encodeURIComponent(profile.id)}`, { method: 'PATCH', orgId: organizationId, body })
      : request<AnyRecord>('/candidate-profiles', { method: 'POST', orgId: organizationId, body: { ...body, is_synthetic: false } }));
    if (result) {
      setProfile(result); setProfileData(toForm(result.data ?? {})); setLoaded({ 'Profile and preferences': true });
      setProfiles(prev => prev.some(p => p.id === result.id) ? prev.map(p => p.id === result.id ? result : p) : [...prev, result]);
      setNotice('Profile saved. Your job matches now use it.');
    }
    setProfileBusy(false);
  }

  async function runAgent(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); setAgentBusy(true); setError(''); setNotice('');
    const result = await withApiError(() => request<AnyRecord>('/agent/runs', { method: 'POST', orgId: organizationId, body: { goal, q, location, employment_type: employmentType } }));
    if (result) { setAgentResult(result); setDecisionTexts({}); setLoaded(prev => ({ ...prev, Overview: false, Approvals: false })); }
    setAgentBusy(false);
  }
  async function decide(jobId: string, decision: 'approved' | 'declined') {
    setAgentBusy(true);
    const result = await withApiError(() => request<AnyRecord>('/agent/decisions', { method: 'POST', orgId: organizationId, body: { job_id: jobId, decision } }));
    if (result) setDecisionTexts(prev => ({ ...prev, [jobId]: text(result.result ?? result.message ?? result.text ?? result) }));
    setAgentBusy(false);
  }

  async function loadApplicationEvents(id: string) {
    setApplicationId(id); setSectionLoading(true);
    const result = await withApiError(() => request<{ items: AnyRecord[] }>(`/applications/${encodeURIComponent(id)}/events`, { orgId: organizationId }));
    if (result) setApplicationEvents(result.items ?? []);
    setSectionLoading(false);
  }
  async function addApplicationEvent(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); if (!applicationId) return;
    setEventBusy(true);
    const body = eventType === 'status_change' ? { event_type: eventType, to_status: toStatus, note: eventNote || null } : { event_type: eventType, note: eventNote };
    const result = await withApiError(() => request<AnyRecord>(`/applications/${encodeURIComponent(applicationId)}/events`, { method: 'POST', orgId: organizationId, body }));
    if (result) {
      setNotice(text(result.message ?? result.text ?? 'Event added.'));
      setEventNote('');
      await loadApplicationEvents(applicationId);
      setLoaded(prev => ({ ...prev, Overview: false, Applications: false }));
    }
    setEventBusy(false);
  }
  async function verifyAudit() {
    setBusy(true); setAuditPermissionDenied(false);
    try {
      const result = await request<AnyRecord>('/audit-events/verify', { orgId: organizationId });
      setAuditVerify(result); setError('');
    } catch (e) {
      if (e instanceof ApiError && e.status === 403) { setAuditPermissionDenied(true); setAuditVerify(null); setError(''); }
      else if (e instanceof ApiError && e.status === 401) goToSignIn();
      else setError(e instanceof Error ? e.message : 'Unable to verify audit integrity.');
    } finally { setBusy(false); }
  }

  if (!API_ROOT) return <NotConnectedWorkspace />;
  if (!ready) return <div className="site-shell py-16"><Message>{bootError || 'Connecting securely…'}</Message></div>;
  if (bootError && !user) return <div className="site-shell py-12"><div className="mx-auto max-w-xl space-y-4"><h1 className="section-title">Workspace connection</h1><Message error>{bootError}</Message><button className={buttonClass} onClick={() => window.location.reload()}>Retry</button></div></div>;

  if (!user) return <div className="site-shell py-12 sm:py-16"><div className="mx-auto grid max-w-5xl gap-8 lg:grid-cols-[.8fr_1.2fr] lg:items-start">
    <div><span className="eyebrow">AI Job Search OS</span><h1 className="display-title">Your career workspace</h1><p className="body-large mt-5">Sign in to continue to your workspace. Your account and data are managed by the secure product API.</p></div>
    <div className="surface-card p-5 sm:p-8"><div className="mb-6 flex gap-2" role="tablist" aria-label="Account access">
      <button type="button" role="tab" aria-selected={authMode === 'login'} className={authMode === 'login' ? primaryClass : buttonClass} onClick={() => { setAuthMode('login'); setError(''); setNotice(''); }}>Sign in</button>
      <button type="button" role="tab" aria-selected={authMode === 'register'} className={authMode === 'register' ? primaryClass : buttonClass} onClick={() => { setAuthMode('register'); setError(''); setNotice(''); }}>Create account</button>
    </div>
    <ErrorLine error={error}/>{notice && <Message>{notice}</Message>}
    {authMode === 'login' ? <form className="space-y-5" onSubmit={handleLogin}>
      <Field label="Email"><input className={inputClass} type="email" name="email" autoComplete="email" required value={signInEmail} onChange={e => setSignInEmail(e.target.value)} /></Field>
      <Field label="Password"><input className={inputClass} type="password" name="password" autoComplete="current-password" required /></Field>
      <button className={primaryClass} type="submit" disabled={busy}>{busy ? 'Signing in…' : 'Sign in'}</button>
    </form> : <form className="space-y-5" onSubmit={handleRegister}>
      <Field label="Display name"><input className={inputClass} autoComplete="name" required value={registerName} onChange={e => setRegisterName(e.target.value)} /></Field>
      <Field label="Email"><input className={inputClass} type="email" autoComplete="email" required value={registerEmail} onChange={e => setRegisterEmail(e.target.value)} /></Field>
      <Field label="Password (at least 12 characters)"><input className={inputClass} type="password" autoComplete="new-password" minLength={12} required value={registerPassword} onChange={e => setRegisterPassword(e.target.value)} /></Field>
      <button className={primaryClass} type="submit" disabled={busy}>{busy ? 'Creating…' : 'Create account'}</button>
      {error === 'Registration is not open yet' && <p className="text-sm"><a className="font-semibold text-brand underline" href="/contact/">Contact us</a></p>}
    </form>}
    </div></div></div>;

  const activeRetry = retryTask ?? (() => loadTab(tab, true));
  const tabButton = (item: Tab, compact = false) => {
    const Icon = tabIcons[item];
    return <button type="button" key={`${compact ? 'mobile' : 'desktop'}-${item}`} role="tab" aria-selected={tab === item} className={`flex shrink-0 items-center gap-2 rounded-lg border px-3 py-2.5 text-left text-sm font-medium focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${tab === item ? 'border-primary bg-primary text-primary-foreground' : 'border-border bg-card text-foreground hover:bg-muted'} ${compact ? '' : 'lg:w-full'}`} onClick={() => { setTab(item); setError(''); }}><Icon size={17} aria-hidden="true"/><span>{item}</span></button>;
  };
  return <div className="site-shell py-8 sm:py-12">
    <div className="grid gap-6 lg:grid-cols-[245px_minmax(0,1fr)]">
      <aside className="surface-card hidden h-fit p-4 lg:block"><p className="mb-4 px-2 text-xs font-bold uppercase tracking-[.16em] text-muted-foreground">Workspace</p><nav className="flex flex-col gap-2" role="tablist" aria-label="Workspace sections">{tabs.map(item => tabButton(item))}</nav></aside>
      <div className="min-w-0">
        <header className="mb-5 flex flex-wrap items-center justify-between gap-4 rounded-2xl border border-border bg-card p-4 sm:p-6"><div><span className="eyebrow">AI Job Search OS</span><h1 className="text-3xl font-semibold sm:text-4xl">{tab}</h1>{memberships.length > 1 ? <label className="mt-2 block text-sm text-muted-foreground">Organization <select className="ml-2 rounded-md border border-input bg-background px-2 py-1 text-foreground" value={organizationId} onChange={e => switchOrganization(e.target.value)}>{memberships.map(m => <option key={m.organization_id} value={m.organization_id}>{text(m.organization_name)}</option>)}</select></label> : <p className="mt-2 text-sm text-muted-foreground">{organizationName || 'Your organization'}</p>}</div><button className={buttonClass} type="button" onClick={signOut} disabled={busy}>Sign out</button></header>
        <nav className="mb-5 flex gap-2 overflow-x-auto pb-2 lg:hidden" role="tablist" aria-label="Workspace sections">{tabs.map(item => tabButton(item, true))}</nav>
        {notice && <div className="mb-5"><Message>{notice}</Message></div>}{error && <div className="mb-5"><ErrorLine error={error}/><button type="button" className={`${buttonClass} mt-3`} onClick={() => void activeRetry()} disabled={sectionLoading}>Retry</button></div>}
        <div className="min-w-0 space-y-5" role="tabpanel" aria-label={tab}>
        {tab === 'Overview' && <Panel title="Overview" loading={sectionLoading} error={error} retry={() => void loadTab('Overview', true)}>
          {board && <DashboardSummary board={board} open={setTab}/>}
          <h3 className="mb-3 mt-8 font-semibold">{overviewUsesDecisions ? 'Recent activity · your decisions' : 'Recent audit events'}</h3>
          {overviewUsesDecisions ? <ListRows items={overviewRecent.slice(0, 6)} empty="No recent decisions returned." render={(item, i) => <div key={item.audit_seq ?? i} className="rounded-lg border border-border p-4 text-sm"><strong>Audit #{text(item.audit_seq)}</strong><p className="mt-1">{text(item.decision)} · {text(item.title)} · {text(item.company)}</p><p className="mt-1 text-muted-foreground">{text(item.created_at)}</p></div>}/> : <ListRows items={overviewRecent.slice(0, 6)} empty="No audit events returned." render={(item, i) => <AuditRow key={item.seq ?? i} item={item}/>}/>}
        </Panel>}

        {tab === 'Live AI Agent' && <JobsPanel orgId={organizationId} onSignedOut={goToSignIn} openProfile={() => setTab('Profile and preferences')} onSaved={() => setLoaded(prev => ({ ...prev, Overview: false, Applications: false }))}/>}

        {tab === 'Profile and preferences' && <Panel title="Profile and preferences" loading={sectionLoading || profileBusy} error={error} retry={() => void loadTab('Profile and preferences', true)}>
          {profiles.length > 1 && <Field label="Choose a profile"><select className={inputClass} disabled={profileBusy} value={profile?.id ?? ''} onChange={e => void loadProfile(e.target.value)}>{profiles.map(p => <option key={p.id} value={p.id}>{text(p.display_name)}{p.is_synthetic && !/synthetic/i.test(p.display_name) ? ' · synthetic' : ''}</option>)}</select></Field>}
          <p className="mb-5 text-sm text-muted-foreground">Your matches, rankings and exclusions are worked out from this profile. Enter only what is true: nothing is added for you.</p>
          <form className="space-y-5" onSubmit={saveProfile}>
            <Field label="Display name"><input className={inputClass} required value={profileName} onChange={e => setProfileName(e.target.value)}/></Field>
            {profileFields.map(([key, label, rows]) => <Field key={key} label={label}>{structured(profileData[key])
              ? <span className="block whitespace-pre-wrap break-words rounded-lg border border-dashed border-border p-4 text-sm font-normal text-muted-foreground">{readable(profileData[key])}{'\n'}Detailed entry: kept as it is, not editable here.</span>
              : rows
              ? <textarea className={inputClass} rows={rows} value={String(profileData[key] ?? '')} onChange={e => setProfileData((d: AnyRecord) => ({ ...d, [key]: e.target.value }))}/>
              : <input className={inputClass} {...(key === 'years' ? { type: 'number', min: 0, max: 80, step: 0.5 } : {})} value={String(profileData[key] ?? '')} onChange={e => setProfileData((d: AnyRecord) => ({ ...d, [key]: e.target.value }))}/>}</Field>)}
            <button type="submit" className={primaryClass} disabled={profileBusy}>{profileBusy ? 'Saving…' : profile ? 'Save profile' : 'Create profile'}</button>
          </form>
        </Panel>}

        {tab === 'Synthetic agent demo' && <Panel title="Synthetic agent demo" loading={agentBusy} error={error} retry={() => void runAgent({ preventDefault() {} } as FormEvent<HTMLFormElement>)}>
          <div className="mb-5 flex flex-wrap gap-2"><Badge>Synthetic jobs</Badge><Badge>Deterministic scoring, no LLM</Badge><Badge>Approvals simulated</Badge><Badge>Uses your saved profile</Badge></div>
          <form className="space-y-5" onSubmit={runAgent}>
            <Field label="Goal"><textarea className={inputClass} rows={4} maxLength={4000} value={goal} onChange={e => setGoal(e.target.value)} placeholder="AI roles in Dubai. Exclude sales and night shifts."/></Field>
            <Field label="Keyword"><input className={inputClass} maxLength={80} value={q} onChange={e => setQ(e.target.value)}/></Field>
            <Field label="Location"><select className={inputClass} value={location} onChange={e => setLocation(e.target.value)}><option value="">Any</option>{(agentResult?.options?.locations ?? []).map((v: any, i: number) => <option key={i} value={typeof v === 'string' ? v : v.value ?? v.name}>{text(typeof v === 'string' ? v : v.label ?? v.name ?? v.value)}</option>)}</select></Field>
            <Field label="Employment type"><select className={inputClass} value={employmentType} onChange={e => setEmploymentType(e.target.value)}><option value="">Any</option>{(agentResult?.options?.employment_types ?? []).map((v: any, i: number) => <option key={i} value={typeof v === 'string' ? v : v.value ?? v.name}>{text(typeof v === 'string' ? v : v.label ?? v.name ?? v.value)}</option>)}</select></Field>
            <button type="submit" className={primaryClass} disabled={agentBusy}>{agentBusy ? 'Running…' : 'Run agent'}</button>
          </form>
          {!agentResult && <p className="mt-6 rounded-lg border border-dashed border-border p-5 text-sm text-muted-foreground">Run the demo to see results returned by the API. No sample jobs are shown here.</p>}
          {agentResult && <div className="mt-8 space-y-6">
            <div className="rounded-xl border border-border bg-muted/40 p-4 text-sm leading-6"><p><strong>Run metadata:</strong> synthetic data: {text(agentResult.synthetic_data)} · LLM used: {text(agentResult.llm_used)} · actions simulated: {text(agentResult.actions_simulated)}</p><p className="mt-2">Catalogue: {text(agentResult.catalogue_size)} · matched: {text(agentResult.matched)} · excluded: {text(agentResult.excluded)} · widened: {text(agentResult.widened)}</p></div>
            <div><h3 className="mb-3 font-semibold">Priorities</h3><div className="grid gap-3 sm:grid-cols-3"><DataGroup title="Keywords" items={agentResult.priorities?.keywords}/><DataGroup title="Locations" items={agentResult.priorities?.locations}/><DataGroup title="Employment types" items={agentResult.priorities?.employment_types}/></div></div>
            <div><h3 className="mb-3 font-semibold">Exclusions</h3><ListRows items={agentResult.exclusions ?? []} empty="No exclusions returned." render={(item, i) => <div key={i} className="rounded-lg border border-border p-4 text-sm"><p><strong>{text(item.term)}</strong> · {text(item.removed)} jobs removed · enforced: {text(item.enforced)}</p>{item.enforced === false && <p className="mt-2 font-medium text-muted-foreground">This exclusion could not be checked against the jobs.</p>}</div>}/>
              {(agentResult.removed ?? []).length > 0 && <ul className="mt-3 space-y-1 text-sm text-muted-foreground">{agentResult.removed.map((item: AnyRecord, i: number) => <li key={i}><strong>{text(item.title)}</strong>: {(item.reasons ?? []).map((r: AnyRecord) => r.reason).join('; ')}</li>)}</ul>}</div>
            <details className="rounded-xl border border-border p-4"><summary className="cursor-pointer font-semibold">How scoring works</summary><p className="mt-3 text-sm leading-6 text-muted-foreground">{(agentResult.method ?? []).join(' ')}</p></details>
            <details className="rounded-xl border border-border p-4"><summary className="cursor-pointer font-semibold">Activity log</summary><ListRows items={agentResult.activity ?? []} empty="No activity returned." render={(item, i) => <div key={i} className="mt-3 rounded-lg bg-muted/50 p-3 text-sm"><p><strong>{text(item.step)}</strong> · {text(item.tool)}</p><p className="mt-1">Input: {text(item.input)}</p><p>Output: {text(item.output)}</p></div>}/></details>
            <div><h3 className="mb-3 font-semibold">Results in API order</h3><ListRows items={agentResult.results ?? []} empty="No results returned." render={(item, i) => <JobCard key={item.job?.id ?? i} item={item} pending={agentBusy} decisionText={decisionTexts[item.job?.id]} decide={decide}/>}/></div>
          </div>}
        </Panel>}

        {tab === 'Approvals' && <Panel title="Approvals" loading={sectionLoading} error={error} retry={() => void loadTab('Approvals', true)}><ListRows items={approvals} empty="No decisions returned." render={(item, i) => <div key={item.audit_seq ?? i} className="rounded-xl border border-border p-4"><div className="mb-2 flex flex-wrap items-center gap-2"><Badge>Simulated</Badge><strong>{text(item.decision)}</strong><span className="text-sm text-muted-foreground">{text(item.created_at)}</span></div><p className="text-sm font-semibold">Audit #{text(item.audit_seq)}</p><p className="mt-1 font-medium">{text(item.title)} · {text(item.company)}</p><p className="mt-1 text-sm text-muted-foreground">Score: {text(item.score)} · {text(item.band)} · Job: {text(item.job_id)}</p></div>}/></Panel>}

        {tab === 'Applications' && <Panel title="Applications" loading={sectionLoading} error={error} retry={() => void loadTab('Applications', true)}>
          <p className="mb-5 rounded-lg bg-muted/60 p-4 text-sm leading-6 text-muted-foreground">Applications are submitted by the candidate on the employer's site.</p>
          <ListRows items={applications} empty="Nothing saved yet. Save a job from the Jobs tab to start tracking it." render={(item, i) => <button type="button" key={item.id ?? i} className={`w-full rounded-xl border p-4 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${applicationId === item.id ? 'border-primary bg-muted/60' : 'border-border hover:bg-muted/40'}`} onClick={() => void loadApplicationEvents(String(item.id))}><strong>{text(item.title)}</strong><span className="text-sm text-muted-foreground"> · {text(item.company)}</span><span className="ml-3 text-sm">{statusLabel(item.status)}</span><span className="float-right text-xs text-muted-foreground">{when(item.updated_at)}</span></button>}/>
          {applicationId && <div className="mt-6 space-y-4"><h3 className="font-semibold">Application events</h3><ListRows items={applicationEvents} empty="No events returned." render={(item, i) => <div key={item.id ?? i} className="rounded-lg border border-border p-3 text-sm"><strong>{text(item.event_type)}</strong> · {item.to_status ? `${statusLabel(item.to_status)} · ` : ''}{item.note ? `${text(item.note)} · ` : ''}{when(item.occurred_at)}</div>}/>
            <form className="space-y-4 rounded-xl border border-border p-4" onSubmit={addApplicationEvent}><Field label="Event type"><select className={inputClass} value={eventType} onChange={e => setEventType(e.target.value as 'status_change' | 'note')}><option value="note">Note</option><option value="status_change">Status change</option></select></Field>{eventType === 'status_change' && <Field label="New status"><select className={inputClass} value={toStatus} onChange={e => setToStatus(e.target.value)}>{statuses.map(s => <option key={s} value={s}>{statusLabel(s)}</option>)}</select></Field>}<Field label="Note"><textarea className={inputClass} rows={3} value={eventNote} onChange={e => setEventNote(e.target.value)} required={eventType === 'note'}/></Field><button className={primaryClass} disabled={eventBusy} type="submit">{eventBusy ? 'Saving…' : 'Add event'}</button></form></div>}
        </Panel>}

        {tab === 'Audit history' && <Panel title="Audit history" loading={sectionLoading || busy} error={error} retry={() => void loadTab('Audit history', true)}>{auditPermissionDenied ? <Message>The full audit log is available to organization admins. Your own decisions and their audit numbers are listed under Approvals.</Message> : <><button type="button" className={`${buttonClass} mb-5`} onClick={verifyAudit} disabled={busy}>Verify integrity</button>{auditVerify && <Message>Integrity result: {text(auditVerify.ok)} · count: {text(auditVerify.count)} · broken at sequence: {text(auditVerify.broken_at_seq)}</Message>}<div className="mt-5"><ListRows items={auditEvents} empty="No audit events returned." render={(item, i) => <AuditRow key={item.seq ?? i} item={item}/>}/></div></>}</Panel>}

        {tab === 'Account' && <Panel title="Account" loading={sectionLoading} error={error} retry={() => void loadTab('Account', true)}><dl className="grid gap-3 sm:grid-cols-2">{Object.entries(account ?? {}).map(([key, value]) => <div key={key} className="rounded-lg border border-border p-4"><dt className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">{key.replaceAll('_', ' ')}</dt><dd className="mt-1 break-words text-sm">{text(value)}</dd></div>)}</dl><p className="mt-6 rounded-lg bg-muted/60 p-4 text-sm leading-6 text-muted-foreground">Password change and account deletion are not available yet.</p><button className={`${buttonClass} mt-5`} type="button" onClick={signOut} disabled={busy}>Sign out</button></Panel>}
      </div>
    </div>
  </div>
</div>;
}

function NotConnectedWorkspace() {
  const capabilities: { title: string; description: string; status: string; icon: LucideIcon }[] = [
    { title: 'Job search agent', description: 'Runs on synthetic jobs.', status: 'Built, synthetic jobs', icon: Bot },
    { title: 'Explained recommendations and skill gaps', description: 'Shows recommendation explanations and skill gaps.', status: 'Built', icon: Sparkles },
    { title: 'Approval centre', description: 'Displays simulated approval actions.', status: 'Built, actions simulated', icon: CheckCheck },
    { title: 'Application tracker', description: 'Tracks application records and events.', status: 'Built', icon: ClipboardList },
    { title: 'Profile and preferences', description: 'Stores profile details and preferences through the API.', status: 'Built', icon: UserRound },
    { title: 'Audit history', description: 'Shows audit history, with the full log available to admins.', status: 'Built, admins see the full log', icon: ScrollText },
    { title: 'Accounts and secure sessions', description: 'Opens after the secure API is connected.', status: 'Built, opens when the API is connected', icon: ShieldCheck },
    { title: 'Live job discovery', description: 'Finds open roles on employers’ public job boards and checks them against your profile and deal-breakers.', status: 'Built, opens when the API is connected', icon: Search },
  ];
  const recordedJobs = [
    { title: 'AI Transformation Manager', company: 'Synthetic Bank Gulf', location: 'Dubai', score: '100', band: 'Strong match', matched: ['AI strategy', 'Stakeholder management', 'Financial services', 'Business case'], missing: [] },
    { title: "Founder's Office Associate, AI Ventures", company: 'Synthetic Venture Studio', location: 'Dubai', score: '100', band: 'Strong match', matched: ['Business case', 'Go-to-market', 'AI strategy'], missing: [] },
    { title: 'Machine Learning Engineer', company: 'Synthetic Vision AI', location: 'Riyadh', score: '51', band: 'Weak match', matched: ['Python'], missing: ['PyTorch', 'MLOps', 'Kubernetes'] },
  ];
  return <div className="site-shell space-y-8 py-10 sm:py-14">
    <div className="mx-auto max-w-6xl space-y-4"><span className="eyebrow">AI Job Search OS workspace</span><h1 className="display-title">Your career workspace</h1><Message>Workspace not connected: the secure API is not configured for this site yet</Message><a className={primaryClass} href="/contact/">Request early access</a></div>
    <section className="mx-auto max-w-6xl" aria-labelledby="workspace-capabilities-title"><h2 id="workspace-capabilities-title" className="section-title mb-5">What the workspace does</h2><div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">{capabilities.map(({ title, description, status, icon: Icon }) => <article key={title} className="rounded-xl border border-border bg-card p-4"><div className="mb-3 flex items-center justify-between gap-3"><span className="grid size-9 place-items-center rounded-lg bg-muted text-brand"><Icon size={18} aria-hidden="true"/></span><span className="rounded-full border border-border bg-muted px-2.5 py-1 text-[11px] font-medium text-muted-foreground">{status}</span></div><h3 className="font-semibold leading-snug">{title}</h3><p className="mt-2 text-sm leading-5 text-muted-foreground">{description}</p></article>)}</div></section>
    <section className="mx-auto max-w-6xl rounded-2xl border border-border bg-card p-5 shadow-sm sm:p-7" aria-labelledby="recorded-run-title"><div className="flex flex-wrap items-start justify-between gap-4"><div><h2 id="recorded-run-title" className="section-title">Recorded agent run</h2></div><span className="rounded-full border border-border bg-muted px-3 py-1 text-xs font-semibold">Recording, not live</span></div><p className="mt-3 text-sm leading-6 text-muted-foreground">Output of the real agent on synthetic jobs, recorded 19 December 2026. Scores come from a fixed formula; no LLM is used.</p>
      <div className="mt-5 rounded-xl bg-muted/60 p-4 text-sm leading-6"><p><strong>Goal:</strong> AI roles in Dubai. Exclude sales and night shifts</p><p className="mt-2"><strong>Exclusions:</strong> sales: removed 1 job</p><p>night shifts: could not be checked, so the user is told</p></div>
      <div className="mt-4 grid gap-3 sm:grid-cols-3"><Stat label="Matched" value={9}/><Stat label="Excluded" value={1}/><Stat label="Ranked" value={8}/></div>
      <p className="mt-6 text-sm font-semibold">Showing 3 of 8</p><div className="mt-3 space-y-3">{recordedJobs.map(job => <article key={job.title} className="rounded-xl border border-border p-4 sm:p-5"><div className="flex flex-wrap items-start justify-between gap-3"><div><h3 className="font-semibold">{job.title}</h3><p className="mt-1 text-sm text-muted-foreground">{job.company} · {job.location}</p></div><div className="flex items-center gap-2"><span className="rounded-full border border-border bg-muted px-3 py-1 text-xs font-semibold">{job.score}</span><span className="rounded-full border border-border bg-muted px-3 py-1 text-xs font-semibold">{job.band}</span></div></div><div className="mt-4 grid gap-3 sm:grid-cols-2"><p className="text-sm leading-6"><strong>Matched:</strong> {job.matched.length ? job.matched.join(', ') : 'none'}</p><p className="text-sm leading-6"><strong>Missing:</strong> {job.missing.length ? job.missing.join(', ') : 'none'}</p></div>{job.band === 'Weak match' && <p className="mt-3 text-sm font-medium text-muted-foreground">Weak matches cannot be approved</p>}</article>)}</div>
      <p className="mt-5 text-sm text-muted-foreground">Approving and declining need a signed-in session.</p>
    </section>
  </div>;
}

function Stat({ label, value }: { label: string; value: number }) { return <div className="rounded-xl border border-border bg-card p-4"><p className="text-sm text-muted-foreground">{label}</p><p className="mt-1 text-2xl font-semibold">{value}</p></div>; }
function Badge({ children }: { children: ReactNode }) { return <span className="inline-flex rounded-full border border-border bg-muted px-3 py-1 text-xs font-medium">{children}</span>; }
function DataGroup({ title, items }: { title: string; items: any }) { return <div className="rounded-lg border border-border p-4"><h4 className="text-sm font-semibold">{title}</h4><p className="mt-2 whitespace-pre-wrap text-sm text-muted-foreground">{text(items ?? [])}</p></div>; }
function AuditRow({ item }: { item: AnyRecord }) { return <div className="rounded-lg border border-border p-4 text-sm"><div className="flex flex-wrap gap-x-3 gap-y-1"><strong>#{text(item.seq)}</strong><span>{text(item.action)}</span><span className="text-muted-foreground">{text(item.created_at)}</span></div><p className="mt-1 text-muted-foreground">{text(item.actor_kind)} · {text(item.target_type)}</p></div>; }
function JobCard({ item, pending, decisionText, decide }: { item: AnyRecord; pending: boolean; decisionText?: string; decide: (id: string, decision: 'approved' | 'declined') => void }) {
  const job = item.job ?? {};
  const canDecide = item.band !== 'Weak match';
  return <article className="rounded-xl border border-border bg-card p-5">
    <div className="flex flex-wrap items-start justify-between gap-3"><div><h4 className="text-lg font-semibold">{text(job.title)}</h4><p className="text-sm text-muted-foreground">{text(job.company)} · {text(job.location)} · {text(job.employment_type)}</p></div><div className="flex gap-2"><Badge>{text(item.score)}</Badge><Badge>{text(item.band)}</Badge></div></div>
    <p className="mt-4 text-sm leading-6">{text(item.explanation)}</p><p className="mt-2 text-sm text-muted-foreground">{text(item.reason)} · Next: {text(item.next_action)}</p>
    <div className="mt-4 grid gap-3 sm:grid-cols-2"><div><p className="text-xs font-semibold uppercase tracking-wide">Matched skills</p><p className="mt-1 whitespace-pre-wrap text-sm text-muted-foreground">{text(item.matched ?? [])}</p></div><div><p className="text-xs font-semibold uppercase tracking-wide">Missing skills</p><p className="mt-1 whitespace-pre-wrap text-sm text-muted-foreground">{text(item.missing ?? [])}</p></div><div><p className="text-xs font-semibold uppercase tracking-wide">Nice-to-have matched</p><p className="mt-1 whitespace-pre-wrap text-sm text-muted-foreground">{text(item.nice_matched ?? [])}</p></div><div><p className="text-xs font-semibold uppercase tracking-wide">Nice-to-have missing</p><p className="mt-1 whitespace-pre-wrap text-sm text-muted-foreground">{text(item.nice_missing ?? [])}</p></div></div>
    {canDecide && <div className="mt-5 flex flex-wrap gap-3"><button className={primaryClass} type="button" disabled={pending} onClick={() => decide(String(job.id), 'approved')}>Approve</button><button className={buttonClass} type="button" disabled={pending} onClick={() => decide(String(job.id), 'declined')}>Decline</button></div>}
    {decisionText && <p className="mt-4 rounded-lg bg-muted p-3 text-sm" role="status" aria-live="polite">{decisionText}</p>}
  </article>;
}

function DashboardSummary({ board, open }: { board: AnyRecord; open: (tab: Tab) => void }) {
  const counts: AnyRecord = board.applications ?? {};
  const missing: string[] = board.profile?.missing ?? [];
  const followUps: AnyRecord[] = board.follow_ups ?? [];
  return <div className="space-y-5">
    <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4"><Stat label="Jobs discovered" value={board.jobs_discovered ?? 0}/><Stat label="AI evaluations" value={board.ai_evaluations ?? 0}/><Stat label="Applications tracked" value={Object.values(counts).reduce((a: number, b: any) => a + Number(b), 0)}/><Stat label="Profile complete, %" value={board.profile?.complete_percent ?? 0}/></div>
    {missing.length > 0 && <div className="rounded-xl border border-border bg-muted/40 p-4 text-sm leading-6"><p><strong>{board.profile?.exists ? 'Still missing from your profile:' : 'Start by creating your profile. It needs:'}</strong> {missing.map(statusLabel).join(', ')}</p><button type="button" className={`${buttonClass} mt-3`} onClick={() => open('Profile and preferences')}>{board.profile?.exists ? 'Complete profile' : 'Create profile'}</button></div>}
    {Object.keys(counts).length > 0 && <div><h3 className="mb-3 font-semibold">Application pipeline</h3><div className="flex flex-wrap gap-2">{statuses.filter(s => counts[s]).map(s => <Badge key={s}>{statusLabel(s)}: {counts[s]}</Badge>)}</div></div>}
    {followUps.length > 0 && <div><h3 className="mb-3 font-semibold">Worth a follow-up: applied over 7 days ago, no update since</h3><ul className="space-y-1 text-sm">{followUps.map(item => <li key={item.id}>{text(item.title)} · {text(item.company)} · last update {when(item.updated_at)}</li>)}</ul></div>}
  </div>;
}

function JobsPanel({ orgId, onSignedOut, openProfile, onSaved }: { orgId: string; onSignedOut: () => void; openProfile: () => void; onSaved: () => void }) {
  const [caps, setCaps] = useState<AnyRecord | null>(null);
  const [found, setFound] = useState<AnyRecord | null>(null);
  const [runs, setRuns] = useState<AnyRecord[]>([]);
  const [tracked, setTracked] = useState<Record<string, string>>({});
  const [evaluations, setEvaluations] = useState<Record<string, AnyRecord>>({});
  const [boards, setBoards] = useState<string[]>([]);
  const [titles, setTitles] = useState('');
  const [places, setPlaces] = useState('');
  const [filter, setFilter] = useState('');
  const [busy, setBusy] = useState('load');
  const [error, setError] = useState('');
  const [needsProfile, setNeedsProfile] = useState('');
  const [summary, setSummary] = useState<AnyRecord | null>(null);

  const attempt = useCallback(async (name: string, task: () => Promise<void>) => {
    setBusy(name); setError('');
    try { await task(); }
    catch (e) {
      if (e instanceof ApiError && e.status === 401) onSignedOut();
      else if (e instanceof ApiError && e.code === 'profile_required') setNeedsProfile(e.message);
      else setError(failure(e));
    } finally { setBusy(''); }
  }, [onSignedOut]);

  const load = useCallback(async (first: boolean) => {
    const get = (path: string) => request<AnyRecord>(path, { orgId });
    const [c, m, r, a, e] = await Promise.all([get('/capabilities'), get('/matches'), get('/discovery/runs'), get('/applications'), get('/evaluations')]);
    setCaps(c); setFound(m); setRuns(r.items ?? []); setNeedsProfile('');
    // Colleagues in the same organization have their own evaluations and applications for the same posting.
    const mine = (x: AnyRecord) => x.profile_id === m.profile?.id;
    setTracked(Object.fromEntries((a.items ?? []).filter(mine).map((x: AnyRecord) => [x.posting_id, x.status])));
    const latest: Record<string, AnyRecord> = {};
    for (const x of (e.items ?? []).filter(mine)) if (!latest[x.posting_id]) latest[x.posting_id] = x;
    setEvaluations(latest);
    if (first) {
      setBoards((c.boards ?? []).slice(0, c.max_boards).map((b: AnyRecord) => b.id));
      setTitles((m.profile?.target_roles ?? []).slice(0, 10).join('\n')); setPlaces((m.profile?.locations ?? []).slice(0, 10).join('\n'));
    }
  }, [orgId]);
  useEffect(() => { void attempt('load', () => load(true)); }, [attempt, load]);

  const search = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    void attempt('search', async () => {
      setSummary(await request<AnyRecord>('/discovery/runs', { method: 'POST', orgId, body: { boards, titles: splitList(titles), locations: splitList(places) } }));
      await load(false); onSaved();
    });
  };
  const save = (job: AnyRecord) => void attempt(job.posting_id, async () => {
    await request('/applications', { method: 'POST', orgId, body: { profile_id: found?.profile?.id, posting_id: job.posting_id, status: 'drafted' } });
    setTracked(prev => ({ ...prev, [job.posting_id]: 'drafted' })); onSaved();
  });
  const showEvaluation = (job: AnyRecord, id: string) => attempt(job.posting_id, async () => {
    for (let i = 0; i < 45; i++) {
      const result = await request<AnyRecord>(`/evaluations/${encodeURIComponent(id)}`, { orgId });
      setEvaluations(prev => ({ ...prev, [job.posting_id]: result }));
      if (result.status !== 'pending') return;
      await new Promise(done => window.setTimeout(done, 2000));
    }
    setError('The AI evaluation is still queued. Open this tab again later to see it.');
  });
  const evaluate = (job: AnyRecord) => void attempt(job.posting_id, async () => {
    const made = await request<AnyRecord>('/evaluations', { method: 'POST', orgId, body: { profile_id: found?.profile?.id, posting_id: job.posting_id } });
    void showEvaluation(job, made.evaluation.id);
  });

  if (needsProfile) return <section className="surface-card p-5 sm:p-7"><h2 className="text-xl font-semibold">Your profile comes first</h2><p className="mt-4 text-sm leading-6 text-muted-foreground">Jobs are ranked against your own skills, experience and deal-breakers.</p><p className="mb-4 mt-2 text-sm font-medium">{statusLabel(needsProfile)}.</p><button type="button" className={primaryClass} onClick={openProfile}>Open profile</button></section>;
  if (!caps || !found) return <section className="surface-card space-y-4 p-5 sm:p-7">{error ? <><Message error>{error}</Message><button type="button" className={buttonClass} onClick={() => void attempt('load', () => load(true))}>Retry</button></> : <Message>Loading your jobs…</Message>}</section>;

  const term = filter.trim().toLowerCase();
  const shown = found.items.filter((x: AnyRecord) => `${x.title} ${x.company} ${x.location ?? ''}`.toLowerCase().includes(term));
  const ranked = shown.filter((x: AnyRecord) => !x.excluded.length);
  const ruledOut = shown.filter((x: AnyRecord) => x.excluded.length);
  return <>
    <section className="surface-card p-5 sm:p-7" aria-labelledby="find-jobs-title">
      <h2 id="find-jobs-title" className="text-xl font-semibold">AI Job Search Agent · live workflow</h2>
      <p className="mt-2 text-sm leading-6 text-muted-foreground">Searches public employer Greenhouse boards, safety-checks and stores the retrieved posting, ranks it against your profile, then offers a separate AI evaluation. You decide which jobs to approve into your shortlist. It never submits an application or contacts an employer.</p>
      <form className="mt-5 space-y-5" onSubmit={search}>
        <fieldset><legend className="form-label">Employers (up to {caps.max_boards})</legend><div className="flex flex-wrap gap-x-5 gap-y-2">{caps.boards.map((b: AnyRecord) => <label key={b.id} className="inline-flex min-h-9 items-center gap-2 text-sm"><input type="checkbox" checked={boards.includes(b.id)} disabled={!boards.includes(b.id) && boards.length >= caps.max_boards} onChange={e => setBoards(prev => e.target.checked ? [...prev, b.id] : prev.filter(x => x !== b.id))}/>{b.name}</label>)}</div></fieldset>
        <div className="grid gap-5 sm:grid-cols-2"><Field label="Title contains all words of (one per line, empty for any)"><textarea className={inputClass} rows={3} value={titles} onChange={e => setTitles(e.target.value)}/></Field><Field label="Location contains (one per line, empty for any)"><textarea className={inputClass} rows={3} value={places} onChange={e => setPlaces(e.target.value)}/></Field></div>
        <button type="submit" className={primaryClass} disabled={busy !== '' || !boards.length}><Search size={17} aria-hidden="true"/>{busy === 'search' ? 'Searching job boards…' : 'Search job boards'}</button>
      </form>
      {error && <div className="mt-5"><Message error>{error}</Message></div>}
      {summary && <div className="mt-5"><Message>{summary.matched} open roles fit the search; {summary.new} new, {summary.known} already stored.{summary.matched > summary.limit ? ` Only the ${summary.limit} most recent are fetched per search: narrow it to see others.` : ''}{summary.board_failures?.map((b: AnyRecord) => ` ${b.board}: ${b.listing_error ? `listing failed (${b.listing_error})` : `${b.detail_failures} posting detail request(s) failed`}.`).join('')}</Message></div>}
      {runs.length > 0 && <details className="mt-5 text-sm"><summary className="cursor-pointer font-semibold">Search history</summary><ul className="mt-2 space-y-1 text-muted-foreground">{runs.map(r => <li key={r.audit_seq}>{new Date(r.created_at).toLocaleString()}: {r.details.matched} matched, {r.details.new} new, {r.details.known} already stored</li>)}</ul></details>}
    </section>
    <section className="surface-card p-5 sm:p-7" aria-labelledby="ranked-jobs-title">
      <div className="mb-5 flex flex-wrap items-end justify-between gap-4"><div><h2 id="ranked-jobs-title" className="text-xl font-semibold">Ranked for {text(found.profile.display_name)}</h2><p className="mt-1 text-sm text-muted-foreground">{ranked.length} ranked · {ruledOut.length} ruled out</p></div><label className="text-sm font-medium">Filter<input className={`${inputClass} mt-1`} type="search" value={filter} onChange={e => setFilter(e.target.value)} placeholder="Title, company or place"/></label></div>
      <details className="mb-5 rounded-xl border border-border p-4 text-sm"><summary className="cursor-pointer font-semibold">How the match score works (no AI)</summary><ul className="mt-3 list-disc space-y-1 pl-5 leading-6 text-muted-foreground">{found.method.map((line: string) => <li key={line}>{line}</li>)}</ul></details>
      {!caps.ai_evaluation && <p className="mb-5 rounded-lg bg-muted/60 p-4 text-sm leading-6 text-muted-foreground">AI evaluation is switched off on this server, so only the match score is shown.</p>}
      <ListRows items={ranked} empty="No jobs to rank yet. Search the job boards above." render={job => <LiveJob key={job.posting_id} job={job} status={tracked[job.posting_id]} evaluation={evaluations[job.posting_id]} canEvaluate={caps.ai_evaluation} pending={busy !== ''} working={busy === job.posting_id} save={save} evaluate={evaluate} show={showEvaluation}/>}/>
      {ruledOut.length > 0 && <details className="mt-6 rounded-xl border border-border p-4"><summary className="cursor-pointer font-semibold">Ruled out by your deal-breakers ({ruledOut.length})</summary><ul className="mt-3 space-y-3 text-sm">{ruledOut.map((job: AnyRecord) => <li key={job.posting_id}><strong>{text(job.title)}</strong> · {text(job.company)} · {text(job.location)}{job.excluded.map((x: AnyRecord) => <p key={x.phrase} className="text-muted-foreground">“{x.phrase}”: {x.reason}</p>)}</li>)}</ul></details>}
    </section>
  </>;
}

function LiveJob({ job, status, evaluation, canEvaluate, pending, working, save, evaluate, show }: { job: AnyRecord; status?: string; evaluation?: AnyRecord; canEvaluate: boolean; pending: boolean; working: boolean; save: (job: AnyRecord) => void; evaluate: (job: AnyRecord) => void; show: (job: AnyRecord, id: string) => unknown }) {
  const safeUrl = typeof job.url === 'string' && /^https?:\/\//i.test(job.url);
  return <article className="rounded-xl border border-border bg-card p-5">
    <div className="flex flex-wrap items-start justify-between gap-3"><div className="min-w-0"><h3 className="text-lg font-semibold">{text(job.title)}</h3><p className="mt-1 text-sm text-muted-foreground">{text(job.company)} · {text(job.location)} · {job.posted_at ? `posted ${when(job.posted_at)}` : 'posting date unavailable'}</p><p className="mt-1 text-xs text-muted-foreground">Retrieved and stored {when(job.found_at)}</p></div><div className="flex gap-2"><Badge>{job.score}</Badge><Badge>{job.band}</Badge></div></div>
    {job.needs_review && <div className="mt-4"><Message error>This posting contains text aimed at an AI tool rather than a reader. Read it yourself before relying on it. It cannot be sent for AI evaluation from here.</Message></div>}
    <dl className="mt-4 grid gap-3 sm:grid-cols-2">{job.parts.map((part: AnyRecord) => <div key={part.name}><dt className="flex justify-between text-xs font-semibold uppercase tracking-wide"><span>{part.name}</span><span>{part.percent}%</span></dt><dd className="mt-1 text-sm text-muted-foreground"><span className="mb-1 block h-1.5 overflow-hidden rounded-full bg-muted"><span className="block h-full bg-brand" style={{ width: `${part.percent}%` }}/></span>{text(part.note)}</dd></div>)}</dl>
    {job.unchecked.length > 0 && <p className="mt-4 text-sm text-muted-foreground"><strong>Check yourself:</strong> {job.unchecked.map((x: AnyRecord) => x.mentioned ? `“${x.phrase}” (the posting says: ${x.mentioned})` : `“${x.phrase}” (not mentioned)`).join('; ')}</p>}
    <details className="mt-4 text-sm"><summary className="cursor-pointer font-semibold">Evidence: {job.evidence.length} of your skills in the posting</summary><ul className="mt-3 space-y-2">{job.evidence.map((x: AnyRecord) => <li key={x.skill}><strong>{x.skill}</strong><span className="block text-muted-foreground">“{x.quote}”</span></li>)}</ul>{job.not_mentioned.length > 0 && <p className="mt-3 text-muted-foreground"><strong>Not mentioned:</strong> {job.not_mentioned.join(', ')}</p>}</details>
    {evaluation && <Evaluation item={evaluation}/>}
    <div className="mt-5 flex flex-wrap items-center gap-3">
      {status ? <Badge>Shortlisted: {statusLabel(status)}</Badge> : <button type="button" className={primaryClass} disabled={pending} onClick={() => save(job)}>Approve and add to shortlist</button>}
      {evaluation && !evaluation.result && evaluation.status !== 'failed' ? <button type="button" className={buttonClass} disabled={pending} onClick={() => void show(job, evaluation.id)}>{working ? 'Waiting for the AI evaluation…' : 'Show AI evaluation'}</button>
        : canEvaluate && !job.needs_review && !evaluation?.result && <button type="button" className={buttonClass} disabled={pending} onClick={() => evaluate(job)}><Sparkles size={16} aria-hidden="true"/>{working ? 'Working…' : 'Evaluate with AI'}</button>}
      {safeUrl && <a className={buttonClass} href={job.url} target="_blank" rel="noopener noreferrer">Open on employer’s site</a>}
    </div>
  </article>;
}

function Evaluation({ item }: { item: AnyRecord }) {
  const result: AnyRecord | null = item.result ?? null;
  if (item.status === 'failed' || item.status === 'held') return <div className="mt-4"><Message error>AI evaluation {item.status === 'held' ? 'held for review' : 'failed'}{item.error?.message ? `: ${text(item.error.message)}` : '.'}</Message></div>;
  if (!result) return <p className="mt-4 text-sm text-muted-foreground" role="status">AI evaluation: {text(item.status)}{item.overall != null ? `, ${item.overall}/100 (${text(item.band)})` : ''}</p>;
  const points = (title: string, items: any) => Array.isArray(items) && items.length > 0 && <div><h4 className="text-sm font-semibold">{title}</h4><ul className="mt-1 list-disc space-y-1 pl-5 text-sm leading-6 text-muted-foreground">{items.map((x: any, i: number) => <li key={i}>{typeof x === 'object' ? Object.values(x).filter(v => typeof v === 'string').join(' ') : text(x)}</li>)}</ul></div>;
  return <section className="mt-5 space-y-4 rounded-xl border border-border bg-muted/40 p-4" aria-label="AI evaluation">
    <div className="flex flex-wrap items-center gap-2"><Sparkles size={16} aria-hidden="true"/><h4 className="font-semibold">AI evaluation</h4>{result.model?.recorded && <Badge>Replay, not a live AI call</Badge>}<Badge>{result.scored ? `${result.overall}/100` : 'Not scored'}</Badge><Badge>{text(result.band)}</Badge><span className="text-xs text-muted-foreground">{text(item.served_by)}</span></div>
    <div className="flex flex-wrap gap-2">{Object.entries(result.gates ?? {}).map(([name, gate]: [string, any]) => <Badge key={name}>{statusLabel(name)}: {text(gate?.verdict ?? gate)}</Badge>)}{Object.entries(result.scores ?? {}).map(([name, score]: [string, any]) => <Badge key={name}>{statusLabel(name)}: {text(score?.score ?? score)}</Badge>)}</div>
    {points('Strengths', result.strengths)}{points('Gaps', result.gaps)}{points('Risks', result.risks)}{points('Questions for you', result.questions_for_candidate)}
    {result.recommendation && <p className="text-sm leading-6"><strong>Recommendation:</strong> {typeof result.recommendation === 'object' ? Object.values(result.recommendation).filter(v => typeof v === 'string').join(': ') : text(result.recommendation)}</p>}
  </section>;
}
