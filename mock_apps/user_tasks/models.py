# The state strings are django-user-tasks' own.
class UserTaskStatus:
    SUCCEEDED = 'Succeeded'
    FAILED = 'Failed'
    CANCELED = 'Canceled'


class UserTaskArtifact:
    class DoesNotExist(Exception):
        pass
