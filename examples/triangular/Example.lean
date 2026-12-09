import Example.Basic

namespace Example

theorem tri_twice (n : Nat) : 2 * tri n = n * (n + 1) := by
  induction n with
  | zero => rfl
  | succ n ih =>
    rw [tri, Nat.mul_add, ih, product_step]

end Example
