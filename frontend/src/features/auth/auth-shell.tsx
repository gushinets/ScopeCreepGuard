import type { ReactNode } from 'react'
import { LanguageSwitcher } from '@/shared/i18n/language-switcher'
import { Brand } from '@/shared/ui/brand'

export function AuthShell({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <main className="auth-shell">
      <section className="auth-access">
        <header className="auth-access-header">
          <Brand />
          <LanguageSwitcher />
        </header>
        <div className="auth-form-surface">
          <h1>{title}</h1>
          {children}
        </div>
      </section>
    </main>
  )
}
