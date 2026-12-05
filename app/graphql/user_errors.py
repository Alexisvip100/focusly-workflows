from collections.abc import Iterator

from graphql.error import GraphQLError
from strawberry.extensions import SchemaExtension

from app.errors import UserError


def _rebuild(error: GraphQLError, message: str, extensions: dict) -> GraphQLError:
    return GraphQLError(
        message=message,
        nodes=error.nodes,
        source=error.source,
        positions=error.positions,
        path=error.path,
        original_error=None,
        extensions=extensions,
    )


class UserErrors(SchemaExtension):
    """What a GraphQL error tells the client.

    - A UserError keeps its message and adds its code (and data) in
      `extensions`, for the client to show its own translated text.
    - Errors GraphQL raises itself (a bad query, a PlanLimitError) pass as
      they are.
    - Anything else is unexpected: the client gets only the code "internal",
      never the exception's text (SQL, Google's raw answer...). The original
      is logged by Schema.process_errors before this runs.
    """

    def on_operation(self) -> Iterator[None]:
        yield
        result = self.execution_context.result
        if not result or not result.errors:
            return
        processed = []
        for error in result.errors:
            original = error.original_error
            if isinstance(original, UserError):
                processed.append(
                    _rebuild(
                        error,
                        original.message,
                        {"code": original.code, **original.data},
                    )
                )
            elif original is None or isinstance(original, GraphQLError):
                processed.append(error)
            else:
                processed.append(
                    _rebuild(error, "Unexpected error.", {"code": "internal"})
                )
        result.errors = processed
