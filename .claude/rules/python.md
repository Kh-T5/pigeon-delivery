---
paths:
  - "**/*.py"
---

# Python code rules

These rules are mandatory for every Python file in this repo.

1. **No inline comments.** `#` comments are prohibited. Explanations go in the module or function docstring. If an explanation does not fit in a docstring, the code needs to be split into a new function or a new file. Tool directives (`# noqa`, `# type: ignore`, `# pragma`, shebangs) are not comments and are allowed.
2. **Complete docstrings everywhere.** Every module (file), class and function has a docstring. Function docstrings describe purpose, every argument, the return value and raised exceptions (Google style: `Args:`, `Returns:`, `Raises:`).
3. **Typing is mandatory.** Every function argument and return value is annotated, including `-> None`. Variables are annotated when declared (`cache: dict[str, int] = {}`).
4. **No abbreviations in names.** A function or variable name must say what it is or does. `cache`, not `c`; `read_csv`, not `read`, for a function that reads a CSV file; `index`, not `i`; `configuration`, not `cfg`.

## Progressive adoption

Most existing Python files were written before these rules existed. Do not rewrite the codebase in one pass.

- Code you write or change must follow the rules.
- When you touch a function, bring that whole function into compliance. When you substantially rework a file, bring the whole file into compliance.
- When you rename a public name (one used by other modules, the API or the tests), update every caller in the same change.
- Commit rule-compliance rewrites separately, never mixed with behavior changes. First, a `refactor(<scope>): ...` commit makes the touched code compliant. Then the behavior change goes in its own commit.
