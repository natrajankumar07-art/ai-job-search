"""AI core: model-provider interface, budgets and versioned AI tasks.

Nothing here sends email, approves, submits or touches the database. A task
receives the data it needs as arguments and returns a result; storage and
queues come in a later milestone.
"""
