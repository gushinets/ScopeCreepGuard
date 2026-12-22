import { createRoot } from 'react-dom/client'
import { RouterProvider } from 'react-router/dom'
import { captureCallback, SessionProvider } from '@/features/auth'
import { LocalizationProvider } from '@/shared/i18n/provider'
import { router } from './router'
import './globals.css'

// The Portal pair is read and erased before the router or any request starts.
captureCallback()

createRoot(document.getElementById('root')!).render(<LocalizationProvider><SessionProvider>
  <RouterProvider router={router()} />
</SessionProvider></LocalizationProvider>)
