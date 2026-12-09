import Lake
open Lake DSL

package expositionExtractor where
  buildDir := (get_config? buildDir).getD ".lake/build"

@[default_target]
lean_exe extract where
  root := `Main
