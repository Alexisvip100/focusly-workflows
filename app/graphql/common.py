from app.errors import UnauthenticatedError


def get_user_id(info) -> str:
    user_id = info.context.get("user_id")
    if not user_id:
        raise UnauthenticatedError("Unauthorized: user is not authenticated")
    return user_id


# The most rows one paginated query returns. The app asks for 500 at most
# (the Tasks page); without a cap one request could ask for every row.
MAX_PAGE_SIZE = 500


def page_size(limit: int) -> int:
    """`limit` within 1..MAX_PAGE_SIZE: asking for more gets the most."""
    return max(1, min(limit, MAX_PAGE_SIZE))
