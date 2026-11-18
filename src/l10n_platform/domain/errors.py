class DomainError(Exception):
    def __init__(
        self,
        code: str,
        status: int,
        title: str,
        *,
        retryable: bool = False,
        retry_after: int | None = None,
    ):
        self.code = code
        self.status = status
        self.title = title
        self.retryable = retryable
        self.retry_after = retry_after
        super().__init__(code)
