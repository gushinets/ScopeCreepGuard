class ManifestRefused(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
