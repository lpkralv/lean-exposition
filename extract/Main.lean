import Lean

open Lean

private def kind : ConstantInfo → String
  | .thmInfo _ => "theorem"
  | .defnInfo _ => "definition"
  | .opaqueInfo _ => "opaque"
  | .axiomInfo _ => "axiom"
  | .inductInfo _ => "inductive"
  | .ctorInfo _ => "constructor"
  | .recInfo _ => "recursor"
  | .quotInfo _ => "quotient"

private def parents : Name → List Name
  | .anonymous => []
  | .str p _ | .num p _ =>
    if p.isAnonymous then [] else p :: parents p

private def generatedSuffix : Name → Bool
  | .str _ s => [
      "recOn", "casesOn", "brecOn", "below", "ibelow", "bInductionOn",
      "noConfusion", "noConfusionType", "inj", "injEq", "sizeOf_spec", "eq_def",
      "eq_unfold", "sunfold", "fun_cases", "fun_induct",
      "ctorIdx", "ctorElim", "ctorElimType", "elim", "ofNat", "ofNat_ctorIdx",
      "enumList", "enumList_getElem?_ctorIdx_eq", "enumList_nodup"
    ].contains s ||
    ["_auxLemma", "_proof_", "_match_", "_mutual"].any (fun pre => s.startsWith pre)
  | _ => false

private def instanceName : Name → Bool
  | .str _ s =>
    match (s.drop 4).toString.toList with
    | c :: _ => s.startsWith "inst" && c.isUpper
    | [] => false
  | _ => false

-- Lean 4.28's foldConsts skips projection type names, while 4.34 includes them.
private def usedConstants (expr : Expr) : IO (Array String) := do
  let names ← IO.mkRef ({} : NameSet)
  expr.forEach fun e =>
    match e with
    | .const n _ | .proj n _ _ => names.modify (·.insert n)
    | _ => pure ()
  return ((← names.get).toArray.map Name.toString).qsort (· < ·)

private def emit (nodes edges : IO.FS.Handle) (mod : String) (c : ConstantInfo) : IO Unit := do
  let name := c.name
  let userName := privateToUserName name
  let src := name.toString
  let parentNames := (parents name ++ parents userName).map Name.toString
  let generated := kind c == "recursor" ||
    (userName :: parents userName).any (fun n => generatedSuffix n || n.isInternalDetail)
  let instanceLike := (userName :: parents userName).any instanceName
  let privateName := isPrivateName name
  let aux := generated || privateName || instanceLike || name.isInternalDetail
  let constructorOf : Option String := match c with
    | .ctorInfo val => some val.induct.toString
    | _ => none
  nodes.putStrLn <| (Json.mkObj [
    ("name", toJson src), ("module", toJson mod), ("kind", toJson (kind c)),
    ("auxiliary", toJson aux), ("internal_detail", toJson name.isInternalDetail),
    ("generated_name", toJson generated), ("instance_name", toJson instanceLike),
    ("private_name", toJson privateName), ("parent_names", toJson parentNames),
    ("mutual", toJson (c.all.map Name.toString)), ("constructor_of", toJson constructorOf)
  ]).compress
  let typeUses ← usedConstants c.type
  let valueUses ← match c.value? (allowOpaque := true) with
    | some value => usedConstants value
    | none => match c with
      | .recInfo rec => do
        let byRule ← rec.rules.mapM fun rule => usedConstants rule.rhs
        pure (byRule.flatMap Array.toList |>.mergeSort (· ≤ ·) |>.eraseDups |>.toArray)
      | _ => pure #[]
  for (part, uses) in [("type", typeUses), ("value", valueUses)] do
    for dst in uses do
      edges.putStrLn <| (Json.mkObj [("src", toJson src), ("src_module", toJson mod), ("dst", toJson dst),
        ("part", toJson part)]).compress

@[noinline] private def extractModule (modules nodes edges : IO.FS.Handle) (mod : String)
    (paths : Array System.FilePath) : IO (Array CompactedRegion) := do
  let parts ← if paths.size == 1 then
    pure #[← readModuleData paths[0]!]
  else
    readModuleDataParts paths
  let some (data, _) := parts[0]?
    | throw <| IO.userError s!"no .olean data for module {mod}"
  if data.isModule && paths.size != 3 then
    throw <| IO.userError s!"missing .olean parts for module {mod}"
  modules.putStrLn <| (Json.mkObj [
    ("module", toJson mod),
    ("imports", toJson (data.imports.map fun i => i.module.toString))
  ]).compress
  let mut seen : NameSet := {}
  -- The richer versions of public declarations take precedence over exported stubs.
  for (data, _) in parts.reverse do
    for c in data.constants do
      unless seen.contains c.name do
        emit nodes edges mod c
        seen := seen.insert c.name
  return parts.map Prod.snd

unsafe def main (args : List String) : IO Unit := do
  let [manifest, moduleFile, nodeFile, edgeFile] := args
    | throw <| IO.userError "usage: extract MODULES.tsv MODULES.jsonl NODES.jsonl EDGES.jsonl"
  let modules ← IO.FS.Handle.mk moduleFile .write
  let nodes ← IO.FS.Handle.mk nodeFile .write
  let edges ← IO.FS.Handle.mk edgeFile .write
  for line in ← IO.FS.lines manifest do
    let mod :: base :: more := line.splitOn "\t"
      | throw <| IO.userError s!"invalid manifest line: {line}"
    let regions ← extractModule modules nodes edges mod ((base :: more).toArray.map System.FilePath.mk)
    for region in regions.reverse do
      region.free
