class AuthError(Exception):
    def __init__(self, code: str, status: int, retry_after: int | None = None):
        self.code, self.status, self.retry_after = code, status, retry_after
        super().__init__(code)
