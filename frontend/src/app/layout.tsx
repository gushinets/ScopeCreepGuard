import { Activity, useState } from 'react'
import { Link, Navigate, Outlet, useLocation } from 'react-router'
import { useTranslations } from 'use-intl'
import { LogOut, ScanLine, FolderOpen, History, FilePenLine, Menu, X, ChevronRight } from 'lucide-react'
import { AuthShell, useSession, ProductSession } from '@/features/auth'
import { useProjects } from '@/features/projects'
import { SaveFeedback } from '@/features/drafts'
import { LanguageSwitcher } from '@/shared/i18n/language-switcher'
import { useWorkspaceNavigation } from '@/shared/ui/navigation'
import { Brand } from '@/shared/ui/brand'
import { Button } from '@/shared/ui/button'
import { publicDestination } from '@/shared/config/navigation'
import { ERROR_CODES } from '@/shared/api/errors'
import { sessionEpoch } from '@/shared/api/session-epoch'
import { WorkspaceProvider } from './workspace'
import { OnboardingProvider, SkipOnboarding, OnboardingGuide } from '@/features/onboarding'

export function ProtectedWorkspace() {
  const { user, phase, error } = useSession()
  const location = useLocation()
  const t = useTranslations()
  const checking = phase === 'checking'
  const hidden = checking || phase === 'suspended'
  if (!checking && !user && !error) return <Navigate to={phase === 'signedOut' ? '/login' : `/login?returnTo=${encodeURIComponent(location.pathname + location.search)}`} replace />
  return <>
    {checking && <main className="p-10" role="status">{t('workspace.loadingTitle')}</main>}
    {error && (!user || hidden) && <AuthShell title={t('auth.sessionUnavailable')}><SessionRetry allowSignOut /></AuthShell>}
    {user && <OnboardingProvider key={user.id}><WorkspaceProvider>
      <Activity mode={hidden ? 'hidden' : 'visible'}><WorkspaceLayout /></Activity>
    </WorkspaceProvider></OnboardingProvider>}
  </>
}

export function PublicAuthLayout() {
  const session = useSession()
  const { user, phase, error } = session
  const t = useTranslations()
  const location = useLocation()
  if (phase === 'checking') return <AuthShell title={t('auth.portalTitle')}><p role="status">{t('auth.sessionChecking')}</p></AuthShell>
  if (phase === 'signedOut' && session.check) return <AuthShell title={t('auth.signedOut')}>
    {session.check === 'pending' ? <p role="status">{t('auth.sessionChecking')}</p> : <SessionRetry />}
  </AuthShell>
  if (error) return <AuthShell title={t('auth.sessionUnavailable')}><SessionRetry allowSignOut /></AuthShell>
  // A retry after a failed callback must reach a new sign-in, not the previous workspace.
  if (user && !user.guest && !location.state?.fromPortalCallback) return <Navigate to={publicDestination(new URLSearchParams(location.search).get('returnTo'))} replace />
  return <Outlet />
}

function SessionRetry({ allowSignOut = false }: { allowSignOut?: boolean }) {
  const { user, phase, error, refresh, logout } = useSession()
  const t = useTranslations()
  const retryLogout = error === ERROR_CODES.logoutFailed
  const checkLogout = error === ERROR_CODES.logoutUnconfirmed
  const [pending, setPending] = useState<'refresh' | 'logout' | null>(null)
  async function run(action: 'refresh' | 'logout') {
    if (action === 'logout' && phase === 'suspended' && user && !window.confirm(t('projects.confirmLeave'))) return
    setPending(action)
    try {
      if (action === 'logout') await logout()
      else await refresh()
    } finally {
      setPending(null)
    }
  }
  return <>
    {pending ? <p role="status">{t(pending === 'logout' ? 'nav.loggingOut' : 'auth.sessionChecking')}</p>
      : <p role="alert">{t(error || 'auth.replacementUnavailable')}</p>}
    <Button type="button" disabled={pending !== null} focusableWhenDisabled onClick={() => { void run(retryLogout ? 'logout' : 'refresh') }}>
      {t('drafts.retry')}
    </Button>
    {allowSignOut && !retryLogout && !checkLogout && <Button type="button" variant="outline" disabled={pending !== null} focusableWhenDisabled onClick={() => { void run('logout') }}>
      {t('nav.logout')}
    </Button>}
  </>
}

function WorkspaceLayout() {
  const { user, logout, error: sessionError } = useSession()
  const { view, setView, beforeLeave } = useWorkspaceNavigation()
  const { isLoadingProjects, projectError, selectedProject } = useProjects()
  const t = useTranslations()
  const [menuOpen, setMenuOpen] = useState(false)
  const [loggingOut, setLoggingOut] = useState(false)
  const active = view === 'new_project' || view === 'edit_project' ? 'projects' : view
  async function leave() {
    const session = sessionEpoch.requestSignal()
    setLoggingOut(true)
    let proceed
    try {
      proceed = await beforeLeave()
    } catch {
      proceed = !session.aborted && window.confirm(t('nav.confirmLogoutWithoutSaving'))
    }
    if (!proceed || session.aborted) {
      setLoggingOut(false)
      return
    }
    await logout()
  }
  const icons = { check: ScanLine, projects: FolderOpen, history: History, drafts: FilePenLine }
  return <div className="workspace-shell"><ProductSession />
    <aside className="workspace-navigation" id="workspace-menu" data-open={menuOpen}>
      <div className="workspace-navigation-inner">
        <Brand />
        <SkipOnboarding />
        <nav aria-label={t('nav.primary')} className="workspace-nav-links">
          {(['check', 'projects', 'history', 'drafts'] as const).map(page => {
            const Icon = icons[page]
            return <button key={page} type="button" onClick={() => { setView(page); setMenuOpen(false) }} aria-current={active === page ? 'page' : undefined}><Icon aria-hidden="true" />{t(`nav.${page}`)}</button>
          })}
        </nav>
        <div className="workspace-account">
          {user?.guest && <Link to="/login" className="text-sm underline">{t('auth.portalAction')}</Link>}
          <button type="button" onClick={() => { void leave() }} disabled={loggingOut} className="inline-flex items-center gap-2 text-sm text-muted-foreground disabled:opacity-60"><LogOut size={16} aria-hidden="true" />{t(loggingOut ? 'nav.loggingOut' : 'nav.logout')}</button>
        </div>
      </div>
    </aside>
    <header className="workspace-topbar">
      <button className="mobile-menu-button" type="button" aria-label={t(menuOpen ? 'design.closeMenu' : 'design.openMenu')} aria-expanded={menuOpen} aria-controls="workspace-menu" onClick={() => setMenuOpen(!menuOpen)}>{menuOpen ? <X size={20} /> : <Menu size={20} />}</button>
      <span className="mobile-brand"><Brand compact /></span><div className="workspace-breadcrumb"><span>{t('design.workspace')}</span><ChevronRight size={14} aria-hidden="true" /><strong>{t(`nav.${active}`)}</strong>{selectedProject && view !== 'history' && <span className="breadcrumb-project"><ChevronRight size={14} aria-hidden="true" /><strong>{selectedProject.name}</strong></span>}</div>
      <LanguageSwitcher />
    </header>
    <div className="mobile-guidance"><SkipOnboarding /></div>
    <div className="workspace-content">
      <main className="workspace-main">
        {sessionError && <div><SessionRetry /></div>}
        {isLoadingProjects ? <div className="panel"><p role="status">{t('workspace.loadingTitle')}</p></div> : projectError ? <p role="alert">{t(projectError)}</p> : <><SaveFeedback /><Outlet /></>}
      </main>
      <footer className="workspace-footer"><p>{t('workspace.footer')}</p></footer>
    </div>
    <OnboardingGuide />
  </div>
}
