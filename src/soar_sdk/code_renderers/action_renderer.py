__lazy_modules__ = {
    "ast",
    "collections.abc",
    "pydantic_core",
    "soar_sdk.action_results",
    "soar_sdk.cli.utils",
    "soar_sdk.code_renderers.renderer",
    "soar_sdk.field_utils",
    "soar_sdk.meta.actions",
    "soar_sdk.params",
    "typing",
}

import ast
from collections.abc import Iterator
from typing import ClassVar

from pydantic_core import PydanticUndefined

from soar_sdk.action_results import ActionOutput
from soar_sdk.cli.utils import normalize_field_name
from soar_sdk.code_renderers.renderer import AstRenderer
from soar_sdk.field_utils import (
    normalize_field_annotation,
    parse_json_schema_extra,
    resolve_required,
)
from soar_sdk.meta.actions import ActionMeta
from soar_sdk.params import Params


class ActionRenderer(AstRenderer[ActionMeta]):
    """Generates code for actions in the Splunk SOAR SDK."""

    # These actions are the same for all apps, so we use stubs instead of templates.
    AST_STUBS: ClassVar[dict[str, ast.FunctionDef]] = {
        "test connectivity": ast.FunctionDef(
            name="test_connectivity",
            args=ast.arguments(
                posonlyargs=[],
                args=[
                    ast.arg(
                        arg="soar", annotation=ast.Name(id="SOARClient", ctx=ast.Load())
                    ),
                    ast.arg(
                        arg="asset", annotation=ast.Name(id="Asset", ctx=ast.Load())
                    ),
                ],
                vararg=None,
                kwonlyargs=[],
                kw_defaults=[],
                kwarg=None,
                defaults=[],
            ),
            returns=ast.Name(id="None", ctx=ast.Load()),
            body=[
                ast.Raise(
                    ast.Call(
                        func=ast.Name(id="NotImplementedError"), args=[], keywords=[]
                    )
                )
            ],
            decorator_list=[
                ast.Call(
                    func=ast.Name(id="app.test_connectivity", ctx=ast.Load()),
                    args=[],
                    keywords=[],
                )
            ],
        ),
        "on poll": ast.FunctionDef(
            name="on_poll",
            args=ast.arguments(
                posonlyargs=[],
                args=[
                    ast.arg(
                        arg="soar", annotation=ast.Name(id="SOARClient", ctx=ast.Load())
                    ),
                    ast.arg(
                        arg="asset", annotation=ast.Name(id="Asset", ctx=ast.Load())
                    ),
                    ast.arg(
                        arg="params",
                        annotation=ast.Name(id="OnPollParams", ctx=ast.Load()),
                    ),
                ],
                vararg=None,
                kwonlyargs=[],
                kw_defaults=[],
                kwarg=None,
                defaults=[],
            ),
            body=[
                ast.Raise(
                    ast.Call(
                        func=ast.Name(id="NotImplementedError"), args=[], keywords=[]
                    )
                )
            ],
            decorator_list=[
                ast.Call(
                    func=ast.Name(id="app.on_poll", ctx=ast.Load()),
                    args=[],
                    keywords=[],
                )
            ],
            returns=ast.Subscript(
                value=ast.Name(id="Iterator", ctx=ast.Load()),
                slice=ast.Subscript(
                    value=ast.Name(id="Union", ctx=ast.Load()),
                    slice=ast.Tuple(
                        elts=[
                            ast.Name(id="Container", ctx=ast.Load()),
                            ast.Name(id="Artifact", ctx=ast.Load()),
                        ],
                        ctx=ast.Load(),
                    ),
                    ctx=ast.Load(),
                ),
                ctx=ast.Load(),
            ),
        ),
        "on es poll": ast.FunctionDef(
            name="on_es_poll",
            args=ast.arguments(
                posonlyargs=[],
                args=[
                    ast.arg(
                        arg="soar", annotation=ast.Name(id="SOARClient", ctx=ast.Load())
                    ),
                    ast.arg(
                        arg="asset", annotation=ast.Name(id="Asset", ctx=ast.Load())
                    ),
                    ast.arg(
                        arg="params",
                        annotation=ast.Name(id="OnESPollParams", ctx=ast.Load()),
                    ),
                ],
                vararg=None,
                kwonlyargs=[],
                kw_defaults=[],
                kwarg=None,
                defaults=[],
            ),
            body=[
                ast.Raise(
                    ast.Call(
                        func=ast.Name(id="NotImplementedError"), args=[], keywords=[]
                    )
                )
            ],
            decorator_list=[
                ast.Call(
                    func=ast.Name(id="app.on_es_poll", ctx=ast.Load()),
                    args=[],
                    keywords=[],
                )
            ],
            returns=ast.Subscript(
                value=ast.Name(id="Iterator", ctx=ast.Load()),
                slice=ast.Subscript(
                    value=ast.Name(id="tuple", ctx=ast.Load()),
                    slice=ast.Tuple(
                        elts=[
                            ast.Name(id="Finding", ctx=ast.Load()),
                            ast.Subscript(
                                value=ast.Name(id="list", ctx=ast.Load()),
                                slice=ast.Name(id="AttachmentInput", ctx=ast.Load()),
                                ctx=ast.Load(),
                            ),
                        ],
                        ctx=ast.Load(),
                    ),
                    ctx=ast.Load(),
                ),
                ctx=ast.Load(),
            ),
        ),
    }

    @property
    def action_meta(self) -> ActionMeta:
        """Returns the action metadata.

        Returns:
            ActionMeta: The metadata for the action.
        """
        return self.context

    @staticmethod
    def _build_annotation(base_type: type, list_depth: int, required: bool) -> ast.expr:
        annotation: ast.expr = ast.Name(id=base_type.__name__, ctx=ast.Load())
        for _ in range(list_depth):
            annotation = ast.Subscript(
                value=ast.Name(id="list", ctx=ast.Load()),
                slice=annotation,
                ctx=ast.Load(),
            )
        if not required:
            annotation = ast.BinOp(
                left=annotation,
                op=ast.BitOr(),
                right=ast.Constant(value=None),
            )
        return annotation

    def render_ast(self) -> Iterator[ast.stmt]:
        """Generates the AST for the action.

        Returns:
            Iterator[ast.AST]: An iterator of AST nodes representing the action, its parameters, and its outputs.
        """
        # Reserved actions have stubs, not templates.
        if (stub := self.AST_STUBS.get(self.action_meta.action)) is not None:
            yield ast.fix_missing_locations(stub)
            return

        # If the parameters class is Params, and not a subclass of Params, we don't need to render it.
        if self.action_meta.parameters is not Params:
            yield self.render_params_ast()

        outputs = list(self.render_outputs_ast())
        yield from iter(outputs)

        return_type = (
            ast.Name(id=self.action_meta.output.__name__, ctx=ast.Load())
            if outputs
            else ast.Name(id="ActionOutput", ctx=ast.Load())
        )

        decorator_keywords = [
            ast.keyword(
                arg="description",
                value=ast.Constant(value=self.action_meta.description),
            ),
            ast.keyword(
                arg="action_type",
                value=ast.Constant(value=self.action_meta.type),
            ),
        ]
        if self.action_meta.action != self.action_meta.identifier.replace("_", " "):
            decorator_keywords.insert(
                0, ast.keyword(arg="name", value=ast.Constant(self.action_meta.action))
            )
        if not self.action_meta.read_only:
            decorator_keywords.append(
                ast.keyword(
                    arg="read_only",
                    value=ast.Constant(value=self.action_meta.read_only),
                )
            )
        if self.action_meta.verbose:
            decorator_keywords.append(
                ast.keyword(
                    arg="verbose",
                    value=ast.Constant(
                        value=self.action_meta.verbose.replace('"', '\\"')
                    ),
                )
            )
        if lock := self.action_meta.lock:
            lock_keywords = []
            if lock.data_path is not None:
                lock_keywords.append(
                    ast.keyword(
                        arg="data_path",
                        value=ast.Constant(value=lock.data_path),
                    )
                )
            if lock.timeout is not None:
                lock_keywords.append(
                    ast.keyword(
                        arg="timeout",
                        value=ast.Constant(value=lock.timeout),
                    )
                )
            decorator_keywords.append(
                ast.keyword(
                    arg="lock",
                    value=ast.Call(
                        func=ast.Name(id="ActionLock", ctx=ast.Load()),
                        args=[],
                        keywords=lock_keywords,
                    ),
                )
            )

        node = ast.FunctionDef(
            name=self.action_meta.identifier,
            args=ast.arguments(
                posonlyargs=[],
                args=[
                    ast.arg(
                        arg="params",
                        annotation=ast.Name(id=self.action_meta.parameters.__name__),
                    ),
                    ast.arg(arg="soar", annotation=ast.Name(id="SOARClient")),
                    ast.arg(arg="asset", annotation=ast.Name(id="Asset")),
                ],
                vararg=None,
                kwonlyargs=[],
                kw_defaults=[],
                kwarg=None,
                defaults=[],
            ),
            body=[
                ast.Raise(
                    ast.Call(
                        func=ast.Name(id="NotImplementedError"), args=[], keywords=[]
                    )
                )
            ],
            decorator_list=[
                ast.Call(
                    func=ast.Name(id="app.action", ctx=ast.Load()),
                    args=[],
                    keywords=decorator_keywords,
                )
            ],
            returns=return_type,
        )
        yield ast.fix_missing_locations(node)

    def render_outputs_ast(
        self, model: type[ActionOutput] | None = None
    ) -> Iterator[ast.ClassDef]:
        """Generates the AST for the action outputs.

        Args:
            model (Type[ActionOutput]): The Pydantic model class to print.

        Returns:
            Iterator[ast.ClassDef]: An iterator of AST ClassDef nodes representing the action outputs.
        """
        if model is None:
            model = self.action_meta.output

        if model is ActionOutput:
            return

        model_tree: dict[str, ast.ClassDef] = {}

        field_defs: list[ast.stmt] = []

        for field_name_str, field in model.model_fields.items():
            annotation = field.annotation
            if annotation is None:
                continue

            normalized = normalize_field_annotation(
                annotation,
                field_name=field_name_str,
                context="Output",
                allow_list=True,
            )

            json_schema_extra = parse_json_schema_extra(field.json_schema_extra)
            required = resolve_required(json_schema_extra, normalized.is_optional)

            field_name = normalize_field_name(field_name_str)
            if field.alias is not None and field.alias != field_name.normalized:
                field_name.original = field.alias
                field_name.modified = True

            field_def_ast = ast.AnnAssign(
                target=ast.Name(id=field_name.normalized, ctx=ast.Store()),
                annotation=self._build_annotation(
                    normalized.base_type, normalized.list_depth, required
                ),
                simple=1,
            )

            if issubclass(normalized.base_type, ActionOutput):
                # If the field is a Pydantic model, recursively print its fields
                # In Pydantic v2, use annotation directly (no field.type_)
                for model_ast in self.render_outputs_ast(normalized.base_type):
                    model_tree[model_ast.name] = model_ast

                if field_name.modified:
                    field_def_ast.value = ast.Call(
                        func=ast.Name(id="OutputField", ctx=ast.Load()),
                        args=[],
                        keywords=[
                            ast.keyword(
                                arg="alias",
                                value=ast.Constant(value=field_name.original),
                            )
                        ],
                    )
            else:
                keywords = []
                extras = {**json_schema_extra}

                if extras or field_name.modified:
                    extras["example_values"] = extras.pop("examples", None)
                    if extras["example_values"] == [True, False]:
                        extras["example_values"] = None

                    for k, v in extras.items():
                        if v is not None:
                            keywords.append(
                                ast.keyword(arg=k, value=ast.Constant(value=v))
                            )

                    if field_name.modified:
                        keywords.append(
                            ast.keyword(
                                arg="alias",
                                value=ast.Constant(value=field_name.original),
                            )
                        )

                if keywords:
                    field_def_ast.value = ast.Call(
                        func=ast.Name(id="OutputField", ctx=ast.Load()),
                        args=[],
                        keywords=keywords,
                    )

            field_defs.append(field_def_ast)

        if not field_defs:
            # If no fields were defined, we add a pass statement to the class body.
            field_defs.append(ast.Pass())

        model_tree[model.__name__] = ast.ClassDef(
            name=model.__name__,
            bases=[ast.Name(id="ActionOutput", ctx=ast.Load())],
            body=field_defs,
            decorator_list=[],
            keywords=[],
        )

        yield from model_tree.values()

    def render_params_ast(self) -> ast.ClassDef:
        """Generates the AST for the action parameters.

        Returns:
            ast.ClassDef: The AST representation of the action parameters.
        """
        params_class_name = self.action_meta.parameters.__name__
        params_class = ast.ClassDef(
            name=params_class_name,
            bases=[ast.Name(id="Params", ctx=ast.Load())],
            body=[],
            decorator_list=[],
            keywords=[],
        )

        for field_name, field_def in self.action_meta.parameters.model_fields.items():
            if field_def.annotation is None:
                continue

            normalized = normalize_field_annotation(
                field_def.annotation,
                field_name=field_name,
                context="Action parameter",
                allow_list=False,
            )

            json_schema_extra = parse_json_schema_extra(field_def.json_schema_extra)
            required = resolve_required(json_schema_extra, normalized.is_optional)
            field_type = self._build_annotation(
                normalized.base_type, normalized.list_depth, required
            )

            param = ast.Call(
                func=ast.Name(id="Param", ctx=ast.Load()),
                args=[],
                keywords=[],
            )

            if field_def.description:
                param.keywords.append(
                    ast.keyword(
                        arg="description",
                        value=ast.Constant(value=field_def.description),
                    )
                )
            if json_schema_extra.get("primary", False):
                param.keywords.append(
                    ast.keyword(arg="primary", value=ast.Constant(value=True))
                )
            if field_def.default not in (PydanticUndefined, None):
                param.keywords.append(
                    ast.keyword(
                        arg="default",
                        value=ast.Constant(value=field_def.default),
                    )
                )
            if value_list := json_schema_extra.get("value_list"):
                param.keywords.append(
                    ast.keyword(
                        arg="value_list",
                        value=ast.List(
                            elts=[ast.Constant(value=v) for v in value_list],
                            ctx=ast.Load(),
                        ),
                    )
                )
            if cef_types := json_schema_extra.get("cef_types"):
                param.keywords.append(
                    ast.keyword(
                        arg="cef_types",
                        value=ast.List(
                            elts=[ast.Constant(value=v) for v in cef_types],
                            ctx=ast.Load(),
                        ),
                    )
                )
            if json_schema_extra.get("allow_list", False):
                param.keywords.append(
                    ast.keyword(arg="allow_list", value=ast.Constant(value=True))
                )
            if json_schema_extra.get("sensitive", False):
                param.keywords.append(
                    ast.keyword(arg="sensitive", value=ast.Constant(value=True))
                )

            if field_def.alias and field_def.alias != field_name:
                param.keywords.append(
                    ast.keyword(
                        arg="alias",
                        value=ast.Constant(value=field_def.alias),
                    )
                )

            field_def_ast = ast.AnnAssign(
                target=ast.Name(id=field_name, ctx=ast.Store()),
                annotation=field_type,
                value=param if param.keywords else None,
                simple=1,
            )

            params_class.body.append(field_def_ast)

        if not params_class.body:
            params_class.body.append(ast.Pass())

        return params_class
