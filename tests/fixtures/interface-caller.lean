namespace Demo

def P (n : Nat) : Prop := n = 0

def zero := 0

theorem shared : P zero := rfl
theorem hidden (n : Nat) (h : n = 0) : P n := h

theorem previous (n : Nat) (h : n = 0) : P n ∧ P 0 :=
  ⟨hidden n h, shared⟩

theorem root (n : Nat) (h : n = 0) : P n ∧ P 0 :=
  ⟨(previous n h).1, shared⟩

end Demo
