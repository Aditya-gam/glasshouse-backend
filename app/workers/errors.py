"""What a job is allowed to raise."""


class JobFailed(RuntimeError):
    """A failed job, named by the type of its cause and nothing else.

    arq logs whatever a job raises and keeps it in Redis for an hour. A gateway error carries the
    whole prompt, so letting one through would log the user's text and leave a readable copy behind
    even after the account is erased. Raise it after leaving the `except` block: inside one, Python
    attaches the original error, and to any other error raised there too.
    """
