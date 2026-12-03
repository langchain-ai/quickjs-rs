//! OXC-backed source transform guest.
//!
//! ABI shape:
//! - Host writes `name` and `source` into linear memory with `qjst_alloc`.
//! - Host calls `qjst_transform(...)`.
//! - On OK, transformed source is available via `qjst_result_ptr/len`.
//! - On error, a diagnostic string is available via `qjst_error_ptr/len`.
//! - Host copies the active slot and calls `qjst_result_free`.

use std::panic::{catch_unwind, AssertUnwindSafe};
use std::path::Path;

use oxc_allocator::{Allocator, Box, TakeIn};
use oxc_ast::ast::{
    Class, ClassType, Declaration, Expression, Program, Statement, VariableDeclaration,
    VariableDeclarationKind,
};
use oxc_ast::{AstBuilder, NONE};
use oxc_codegen::{Codegen, CodegenOptions};
use oxc_parser::Parser;
use oxc_semantic::SemanticBuilder;
use oxc_span::SourceType;
use oxc_transformer::{TransformOptions, Transformer};

mod mem;

const STATUS_OK: i32 = 0;
const STATUS_UNCHANGED: i32 = 1;
const STATUS_BAD_INPUT: i32 = 2;
const STATUS_PARSE_ERROR: i32 = 3;
const STATUS_TRANSFORM_ERROR: i32 = 4;
const STATUS_PANIC: i32 = 5;

const FLAG_SOURCE_TS: u32 = 1 << 0;
const FLAG_SOURCE_TSX: u32 = 1 << 1;
const FLAG_STRIP_TYPESCRIPT: u32 = 1 << 8;
const FLAG_TOP_LEVEL_CONST_TO_VAR: u32 = 1 << 9;
const FLAG_SOURCE_MASK: u32 = FLAG_SOURCE_TS | FLAG_SOURCE_TSX;
const FLAG_PASS_MASK: u32 = FLAG_STRIP_TYPESCRIPT | FLAG_TOP_LEVEL_CONST_TO_VAR;

#[no_mangle]
pub extern "C" fn qjst_transform(
    name_ptr: *const u8,
    name_len: usize,
    source_ptr: *const u8,
    source_len: usize,
    flags: u32,
) -> i32 {
    mem::qjst_result_free();
    let outcome = catch_unwind(AssertUnwindSafe(|| {
        let name = match mem::read_utf8(name_ptr, name_len) {
            Some(name) => name,
            None => return Err(TransformFailure::bad_input("invalid module name")),
        };
        let source = match mem::read_utf8(source_ptr, source_len) {
            Some(source) => source,
            None => return Err(TransformFailure::bad_input("invalid module source")),
        };
        transform_module_source(name, source, flags)
    }));

    match outcome {
        Ok(Ok(Some(code))) => {
            mem::set_result(code.into_bytes());
            STATUS_OK
        }
        Ok(Ok(None)) => STATUS_UNCHANGED,
        Ok(Err(err)) => {
            mem::set_error(err.message.into_bytes());
            err.status
        }
        Err(_) => {
            mem::set_error(b"transform guest panicked".to_vec());
            STATUS_PANIC
        }
    }
}

struct TransformFailure {
    status: i32,
    message: String,
}

impl TransformFailure {
    fn bad_input(message: impl Into<String>) -> Self {
        Self {
            status: STATUS_BAD_INPUT,
            message: message.into(),
        }
    }

    fn parse(message: impl Into<String>) -> Self {
        Self {
            status: STATUS_PARSE_ERROR,
            message: message.into(),
        }
    }

    fn transform(message: impl Into<String>) -> Self {
        Self {
            status: STATUS_TRANSFORM_ERROR,
            message: message.into(),
        }
    }
}

fn transform_module_source(
    name: &str,
    source: &str,
    flags: u32,
) -> Result<Option<String>, TransformFailure> {
    let Some(config) = TransformConfig::from_flags(flags)? else {
        return Ok(None);
    };

    let allocator = Allocator::default();
    let parser_return = Parser::new(&allocator, source, config.source_type).parse();
    if !parser_return.diagnostics.is_empty() {
        return Err(TransformFailure::parse(format_diagnostics(
            "source parse error",
            name,
            parser_return.diagnostics,
        )));
    }

    let mut program = parser_return.program;
    if config.strip_typescript {
        run_typescript_transform(&allocator, name, &mut program)?;
    }
    if config.top_level_const_to_var {
        rewrite_top_level_declarations_to_var(&allocator, &mut program);
    }

    Ok(Some(codegen(&program)))
}

struct TransformConfig {
    source_type: SourceType,
    strip_typescript: bool,
    top_level_const_to_var: bool,
}

impl TransformConfig {
    fn from_flags(flags: u32) -> Result<Option<Self>, TransformFailure> {
        if flags & FLAG_PASS_MASK == 0 {
            return Ok(None);
        }

        let source_flags = flags & FLAG_SOURCE_MASK;
        if source_flags == FLAG_SOURCE_MASK {
            return Err(TransformFailure::bad_input(
                "source kind cannot be both TypeScript and TSX",
            ));
        }

        let strip_typescript = flags & FLAG_STRIP_TYPESCRIPT != 0;
        let top_level_const_to_var = flags & FLAG_TOP_LEVEL_CONST_TO_VAR != 0;

        if strip_typescript && source_flags == 0 {
            return Err(TransformFailure::bad_input(
                "TypeScript stripping requires a TypeScript source kind",
            ));
        }

        let source_type = if source_flags == FLAG_SOURCE_TSX {
            SourceType::tsx().with_module(true)
        } else if source_flags == FLAG_SOURCE_TS {
            SourceType::ts().with_module(true)
        } else {
            SourceType::mjs()
        };

        Ok(Some(Self {
            source_type,
            strip_typescript,
            top_level_const_to_var,
        }))
    }
}

fn run_typescript_transform<'a>(
    allocator: &'a Allocator,
    name: &str,
    program: &mut Program<'a>,
) -> Result<(), TransformFailure> {
    let semantic_return = SemanticBuilder::new()
        .with_excess_capacity(2.0)
        .with_enum_eval(true)
        .build(program);
    let scoping = semantic_return.semantic.into_scoping();
    let options = TransformOptions::default();
    let transform_return =
        Transformer::new(allocator, Path::new(name), &options).build_with_scoping(scoping, program);
    if !transform_return.diagnostics.is_empty() {
        return Err(TransformFailure::transform(format_diagnostics(
            "TypeScript transform error",
            name,
            transform_return.diagnostics,
        )));
    }
    Ok(())
}

/// Turns each top-level `const`, `let` and named `class` declaration into a
/// `var` declaration, so a later script on the same global object can declare
/// the name again. Declarations in blocks, loops and functions keep their kind.
fn rewrite_top_level_declarations_to_var<'a>(allocator: &'a Allocator, program: &mut Program<'a>) {
    let ast = AstBuilder::new(allocator);
    for statement in &mut program.body {
        match statement {
            Statement::VariableDeclaration(declaration) => {
                rewrite_lexical_declaration_kind(ast, declaration);
            }
            Statement::ClassDeclaration(class) if is_rewritable_class(class) => {
                let class = class.take_in_box(allocator);
                *statement = Statement::VariableDeclaration(class_to_var(ast, class));
            }
            Statement::ExportNamedDeclaration(export) => match export.declaration.as_mut() {
                Some(Declaration::VariableDeclaration(declaration)) => {
                    rewrite_lexical_declaration_kind(ast, declaration);
                }
                Some(Declaration::ClassDeclaration(class)) if is_rewritable_class(class) => {
                    let class = class.take_in_box(allocator);
                    export.declaration =
                        Some(Declaration::VariableDeclaration(class_to_var(ast, class)));
                }
                _ => {}
            },
            _ => {}
        }
    }
}

/// Rewrites `const` and `let`. `using` and `await using` keep their kind:
/// as `var` they would no longer dispose their value.
///
/// `let x;` becomes `var x = void 0;`: a bare `var x;` would keep the value an
/// earlier script gave `x`, where `let x;` starts it at `undefined`.
fn rewrite_lexical_declaration_kind<'a>(
    ast: AstBuilder<'a>,
    declaration: &mut VariableDeclaration<'a>,
) {
    if !matches!(
        declaration.kind,
        VariableDeclarationKind::Const | VariableDeclarationKind::Let
    ) {
        return;
    }
    declaration.kind = VariableDeclarationKind::Var;
    for declarator in &mut declaration.declarations {
        declarator.kind = VariableDeclarationKind::Var;
        if declarator.init.is_none() && declarator.id.is_binding_identifier() {
            declarator.init = Some(ast.void_0(declarator.span));
        }
    }
}

/// A TypeScript `declare class` emits no code and an `abstract class` has no
/// expression form, so both stay declarations.
fn is_rewritable_class(class: &Class<'_>) -> bool {
    class.id.is_some() && !class.declare && !class.r#abstract
}

/// `class K {}` becomes `var K = class K {}`. The class expression keeps its
/// name, so `K.name` and references to `K` inside the body are unchanged.
fn class_to_var<'a>(
    ast: AstBuilder<'a>,
    mut class: Box<'a, Class<'a>>,
) -> Box<'a, VariableDeclaration<'a>> {
    let span = class.span;
    let id = class.id.as_ref().expect("rewritable classes are named");
    let binding = ast.binding_pattern_binding_identifier(id.span, id.name);
    class.r#type = ClassType::ClassExpression;
    let declarator = ast.variable_declarator(
        span,
        VariableDeclarationKind::Var,
        binding,
        NONE,
        Some(Expression::ClassExpression(class)),
        false,
    );
    ast.alloc_variable_declaration(
        span,
        VariableDeclarationKind::Var,
        ast.vec1(declarator),
        false,
    )
}

fn codegen(program: &Program<'_>) -> String {
    Codegen::new()
        .with_options(CodegenOptions::default())
        .build(program)
        .code
}

fn format_diagnostics<T>(prefix: &str, name: &str, diagnostics: T) -> String
where
    T: IntoIterator,
    T::Item: std::fmt::Display,
{
    let messages: Vec<String> = diagnostics
        .into_iter()
        .map(|diagnostic| diagnostic.to_string())
        .collect();
    if messages.is_empty() {
        format!("{prefix} in {name}")
    } else {
        format!("{prefix} in {name}: {}", messages.join("; "))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn rewrite(source: &str) -> String {
        rewrite_with(source, FLAG_TOP_LEVEL_CONST_TO_VAR)
    }

    fn rewrite_with(source: &str, flags: u32) -> String {
        match transform_module_source("eval.js", source, flags) {
            Ok(Some(code)) => code,
            Ok(None) => panic!("transform left the source unchanged"),
            Err(err) => panic!("transform failed: {}", err.message),
        }
    }

    #[test]
    fn rewrites_top_level_const_and_let_to_var() {
        let code = rewrite("const a = 1, b = 2;\nlet c, d = 3;\nlet { e, f: [g] } = o;");
        assert!(code.contains("var a = 1, b = 2;"), "{code}");
        assert!(code.contains("var c = void 0, d = 3;"), "{code}");
        assert!(code.contains("var { e, f: [g] } = o;"), "{code}");
    }

    #[test]
    fn initializes_uninitialized_let_to_undefined() {
        let code = rewrite("let a, b = 1;");
        assert!(code.contains("var a = void 0, b = 1;"), "{code}");
    }

    #[test]
    fn rewrites_exported_const_and_let_to_var() {
        let code = rewrite("export const a = 1;\nexport let b = 2;");
        assert!(code.contains("export var a = 1;"), "{code}");
        assert!(code.contains("export var b = 2;"), "{code}");
    }

    #[test]
    fn rewrites_top_level_class_to_named_class_expression() {
        let code = rewrite("class K extends B { m() { return K; } }");
        assert!(code.starts_with("var K = class K extends B {"), "{code}");
        assert!(code.contains("return K;"), "{code}");
    }

    #[test]
    fn rewrites_exported_class_to_var() {
        let code = rewrite("export class K {}");
        assert!(code.contains("export var K = class K {};"), "{code}");
    }

    #[test]
    fn keeps_export_default_class() {
        let code = rewrite("export default class K {}");
        assert!(code.contains("export default class K {}"), "{code}");
    }

    #[test]
    fn keeps_declarations_in_blocks() {
        let code = rewrite("{ const a = 1; let b = 2; class K {} }");
        assert!(code.contains("const a = 1;"), "{code}");
        assert!(code.contains("let b = 2;"), "{code}");
        assert!(code.contains("class K {}"), "{code}");
        assert!(!code.contains("var"), "{code}");
    }

    #[test]
    fn keeps_loop_let() {
        let code = rewrite("for (let i = 0; i < 1; i++) {}\nfor (const k of ks) {}");
        assert!(code.contains("for (let i = 0;"), "{code}");
        assert!(code.contains("for (const k of ks)"), "{code}");
    }

    #[test]
    fn keeps_declarations_in_functions() {
        let code = rewrite("function f() { let a = 1; const b = 2; class K {} }");
        assert!(code.contains("let a = 1;"), "{code}");
        assert!(code.contains("const b = 2;"), "{code}");
        assert!(code.contains("class K {}"), "{code}");
        assert!(!code.contains("var"), "{code}");
    }

    #[test]
    fn keeps_using_declarations() {
        let code = rewrite("using r = open();");
        assert!(code.contains("using r = open();"), "{code}");
    }

    #[test]
    fn rewrites_abstract_class_once_typescript_is_stripped() {
        let flags = FLAG_TOP_LEVEL_CONST_TO_VAR | FLAG_SOURCE_TS | FLAG_STRIP_TYPESCRIPT;
        let code = rewrite_with("abstract class A { abstract m(): void; }", flags);
        assert!(code.contains("var A = class A {};"), "{code}");
    }

    #[test]
    fn keeps_typescript_only_classes_when_types_are_kept() {
        let flags = FLAG_TOP_LEVEL_CONST_TO_VAR | FLAG_SOURCE_TS;
        let code = rewrite_with("abstract class A {}\ndeclare class D {}", flags);
        assert!(code.contains("abstract class A {}"), "{code}");
        assert!(code.contains("declare class D {}"), "{code}");
    }
}
