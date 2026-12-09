namespace Example

mutual
  inductive Tree where
    | leaf
    | branch (children : Forest)
  inductive Forest where
    | cons (head : Tree) (tail : Forest)
    | nil
end

end Example

namespace Example

structure Box where
  tree : Tree

theorem box_eta (b : Box) : Box.mk b.tree = b := by
  cases b
  rfl

-- Generate a proxy equivalence and an instance using it, as a deriving
-- handler would, without depending on Mathlib in the fixture.
structure Iso (α β : Type) where
  toFun : α → β
  invFun : β → α
  leftInv : ∀ x, invFun (toFun x) = x
  rightInv : ∀ x, toFun (invFun x) = x

set_option hygiene false in
macro "derive_box_proxy" : command => `(
  section
    def Box.proxyTypeEquiv : Iso Tree Box :=
      ⟨Box.mk, Box.tree, fun _ => rfl, box_eta⟩
    instance instInhabitedBox : Inhabited Box :=
      ⟨Box.proxyTypeEquiv.toFun Tree.leaf⟩
  end)

derive_box_proxy

theorem root (b : Box) : b = b := rfl
theorem unrelated : True := True.intro

end Example
