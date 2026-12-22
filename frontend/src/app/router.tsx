import { createBrowserRouter, Navigate, useLocation } from 'react-router'
import { PortalCallbackPage, PortalSignIn } from '@/features/auth'
import { ProtectedWorkspace, PublicAuthLayout } from './layout'
import { CheckPage, ProjectsPage, NewProjectPage, EditProjectPage, HistoryPage, DraftsPage } from '@/pages/screens'
import { adoptHistoryState } from '@/shared/config/navigation'

function CheckAlias() { const location = useLocation(); return <Navigate to={`/${location.search}${location.hash}`} replace /> }
function NotFound() { return <main className="p-10"><h1>404</h1><a href="/">Scope Creep Guard</a></main> }
/** Links from removed local accounts lead to Portal sign-in without carrying their fragment. */
function RemovedAccountLink() { return <Navigate to="/login" replace /> }
export const routes = [
  { path: '/portal-session/callback', element: <PortalCallbackPage /> },
  { path: '/forgot-password', element: <RemovedAccountLink /> },
  { path: '/reset-password', element: <RemovedAccountLink /> },
  { path: '/verify-email', element: <RemovedAccountLink /> },
  { path: '/confirm-email', element: <RemovedAccountLink /> },
  { element: <PublicAuthLayout />, children: [{ path: '/login', element: <PortalSignIn /> }, { path: '/register', element: <PortalSignIn /> }] },
  { element: <ProtectedWorkspace />, children: [
    { path: '/', element: <CheckPage /> }, { path: '/check', element: <CheckAlias /> },
    { path: '/projects', element: <ProjectsPage /> }, { path: '/projects/new', element: <NewProjectPage /> },
    { path: '/projects/:projectId/edit', element: <EditProjectPage /> }, { path: '/history', element: <HistoryPage /> },
    { path: '/drafts', element: <DraftsPage /> },
  ] }, { path: '*', element: <NotFound /> },
]
export const router = () => { adoptHistoryState(); return createBrowserRouter(routes) }
