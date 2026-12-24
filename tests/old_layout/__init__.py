"""Writers of the 2.x storage layout, kept for the migration tests (3.0).

3.0 removed the classic participant states (``SQLiteParticipantState`` and
``PostgreSQLParticipantState``) and the ADR-033 event stores (``SQLiteEventStore`` and
``PostgreSQLEventStore``). ``sagaz migrate unify`` still copies their tables into the
saga log, so the tests that check the copy fill those tables with the 2.x code, moved here.
The same holds for the 2.x tracker's saga records (``tracker_records``).
"""
