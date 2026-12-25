"""A fleet of benches on one shared project, simulated: do hub records and git merges lose
an edit, and does it ever end?

Everything is on a fake clock, in one process: a hub with the rule of ``publish_project``,
links that are slow, break and lose answers, and benches whose users edit at random, fall
out, crash and have files held open. The benches of this version run the shipped
``core/recordstate`` and ``core/recordmerge``, the released ones their released code
(``releases``). Every edit has a token, and at the end a ledger looks for each: it is in the
project, somebody who had seen it has replaced it, or an open question holds it. Else it is
lost.

    sim          clock, hub, links, benches, the world they live in
    contents     the project they start from, and what a set of files says
    ledger       who changed what, having seen what
    gitmodel     git, in memory: as 1.4.x merges, and a model of a merge by the library
    disk         the real store on a disk that can lose power at every step
    situations   the fleets and troubles that are measured
    faults       planted mistakes: the simulation has to notice them

    python -m tests.fleet --help        longer runs by hand
"""
