export function getAuthSecret() {
  const secret = process.env.AUTH_SECRET
  if (!secret) {
    console.error(
      JSON.stringify({
        event: 'config_missing',
        variable: 'AUTH_SECRET',
        source: 'lib/auth/session.ts',
      }),
    )
    throw new Error('AUTH_SECRET is required')
  }
  return new TextEncoder().encode(secret)
}
