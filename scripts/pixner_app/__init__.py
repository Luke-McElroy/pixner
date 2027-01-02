"""pixner_app — clean-architecture package for the pixner host scripts.

Layout (see REMOVED.md for the extraction ledger):
  * pixner_app.connect         shared kernel (stdlib-only): constants, env
                               aliases, errors, state dir / adb / redaction /
                               private-file helpers
  * pixner_app.domain.android  pure parsers for Android and VM output
  * pixner_app.domain.policy   pure profile/charge/status/verdict policies
  * pixner_app.domain.deploy   pure deploy/rollback/remove planners
  * pixner_app.domain.ui_xml   UI hierarchy XML parsing and node selection

Dependency rule: domain modules import stdlib + pixner_app.connect only; the
kernel imports nothing from the app. Top-level scripts (pixner.py, ui-tap.py,
pixner-tui.py) import these modules so their own module namespaces stay
unchanged.
"""
