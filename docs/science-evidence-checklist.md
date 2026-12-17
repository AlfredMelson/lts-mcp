# Before working on a science challenge

1. Open the **individual challenge page**, not just the catalogue preview. Write down the exact quantity, units, verification mode, and what would qualify as an improvement. For a Lean challenge, find the accepted formal statement.
2. Keep three questions separate: **Did the program reproduce its output? Is that output rigorously justified? Does it meet this challenge’s target?** Passing one does not answer the others.
3. For certified computation, follow the challenge-specific instructions. The generic interval comparison uses exact rational strings and checks that the program's interval lies inside the declared interval. If the record has no machine-readable target, do not infer acceptance from the comparison. A maintainer still has to evaluate the evidence against the challenge.

### Worked example: a legitimate baseline that does not qualify as progress

The [cubic-lattice dimer challenge](https://lefttosolve.com/physics/p/cubic-lattice-dimer-constant) measures natural-log entropy **per lattice site**. In the December 17 trial, a rigorous baseline used the interval [0.440075, 0.4576]. The local interval comparator accepted its format and containment. But neither endpoint improved the challenge’s published targets at the time, so that result was **not a submission candidate**.

A mathematical model can also ask for evidence beyond a single interval, such as a certified parameter box or an analytic reduction. If the challenge text asks for something that the generic starter does not explain, ask how to package that evidence before starting a large run. A numerical plot or a format pass does not replace the required certificate.

Official references: [physics verification](https://lefttosolve.com/physics/verify) and [biology verification](https://lefttosolve.com/biology/verify).
