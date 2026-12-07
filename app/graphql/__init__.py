import strawberry
from graphql.validation import NoSchemaIntrospectionCustomRule
from strawberry.extensions import (
    AddValidationRules,
    MaxAliasesLimiter,
    QueryDepthLimiter,
)

from app.config import settings
from app.errors import UserError
from app.graphql.extensions import MaxTokensLimit, TransactionalMutationExtension
from app.graphql.user_errors import UserErrors
from app.modules.task.presentation.graphql import TaskQuery, TaskMutation, TagQuery
from app.modules.workspace.presentation.graphql import (
    WorkspaceQuery,
    WorkspaceMutation,
    ProjectGroupQuery,
    ProjectGroupMutation,
)
from app.modules.insights.presentation.graphql import InsightsQuery
from app.modules.notification.presentation.graphql import (
    NotificationQuery,
    NotificationMutation,
)
from app.modules.canvas.presentation.graphql import CanvasQuery, CanvasMutation


@strawberry.type
class Query(
    TaskQuery,
    WorkspaceQuery,
    TagQuery,
    InsightsQuery,
    ProjectGroupQuery,
    NotificationQuery,
    CanvasQuery,
):
    """Combined Query class with all entity queries"""

    pass


@strawberry.type
class Mutation(
    TaskMutation,
    WorkspaceMutation,
    ProjectGroupMutation,
    NotificationMutation,
    CanvasMutation,
):
    """Combined Mutation class with all entity mutations"""

    pass


# In production the schema isn't handed to whoever asks (introspection is
# a map of the whole API); the app never needs it. __typename still works.
_production_rules = (
    [AddValidationRules([NoSchemaIntrospectionCustomRule])]
    if settings.IS_PRODUCTION
    else []
)


class FocuslySchema(strawberry.Schema):
    def process_errors(self, errors, execution_context=None):
        # A UserError is expected (a missing task, an expired link): no stack
        # trace in the logs for it, only for the unexpected ones
        unexpected = [e for e in errors if not isinstance(e.original_error, UserError)]
        if unexpected:
            super().process_errors(unexpected, execution_context)


MAX_QUERY_DEPTH = 10
MAX_QUERY_ALIASES = 15
MAX_QUERY_TOKENS = 5000

schema = FocuslySchema(
    query=Query,
    mutation=Mutation,
    extensions=[
        # Refused before anything runs: no query of the app comes close
        # (deepest 3 levels, 1 alias, ~140 tokens), while a crafted one could
        # make a single request do the work of thousands.
        QueryDepthLimiter(max_depth=MAX_QUERY_DEPTH),
        MaxAliasesLimiter(max_alias_count=MAX_QUERY_ALIASES),
        MaxTokensLimit(max_token_count=MAX_QUERY_TOKENS),
        TransactionalMutationExtension,
        UserErrors,
        *_production_rules,
    ],
)
