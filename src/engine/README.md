# engine

The CLI builds and resumes runs, stages proof material for writers and reviewers, and exports the resulting manuscript.

`manuscript_layout.py` checks layout and repair growth. `review_layout.py` binds layout holds to review rounds. `layout_stage.py` gates release and uses `statement_invariance.py` to compare protected content before compiling LaTeX. `front_matter.py` renders and protects the target’s fixed header and disclaimer. [Layout workflow](../../docs/GUIDE.md#layout-before-release)
