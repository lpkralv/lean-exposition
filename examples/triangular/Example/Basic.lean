namespace Example

def tri : Nat → Nat
  | 0 => 0
  | n + 1 => tri n + (n + 1)

theorem product_step (n : Nat) :
    n * (n + 1) + 2 * (n + 1) = (n + 1) * (n + 2) := by
  rw [Nat.mul_succ (n + 1), Nat.succ_mul n, Nat.two_mul, Nat.add_assoc (n * (n + 1))]

theorem unrelated (n : Nat) : n + 0 = n := rfl

end Example
