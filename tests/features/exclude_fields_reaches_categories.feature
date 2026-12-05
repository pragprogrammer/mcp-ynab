Feature: exclude_fields reaches every part of the reply, and a wrong name is an error

  Scenario Outline: A category field I leave out is gone from every category
    Given my plan has categories with targets
    When I ask <tool> to leave out "goal_type"
    Then no category in the reply has "goal_type"
    And every other category field is in the reply

    Examples:
      | tool            |
      | get_month       |
      | list_categories |

  Scenario: A field the month and its categories share is left out of both
    Given my plan has categories with notes
    When I ask get_month to leave out "note"
    Then neither the month nor any category in the reply has "note"

  Scenario Outline: An empty list returns every field, categories included
    Given my plan has categories with targets
    When I ask <tool> with an empty list of fields to leave out
    Then every category in the reply has every category field

    Examples:
      | tool            |
      | get_month       |
      | list_categories |

  Scenario Outline: Not passing a list still hides the usual fields
    Given my plan has categories with targets
    When I ask <tool> without a list of fields to leave out
    Then every category in the reply has every category field except the ones FIELDS.md says are hidden by default

    Examples:
      | tool            |
      | get_month       |
      | list_categories |

  Scenario Outline: A field name that doesn't exist is an error that names it
    When I ask <tool> to leave out "goal_typo"
    Then I get an error naming "goal_typo"
    And the error lists the field names I can use

    Examples:
      | tool              |
      | get_month         |
      | list_categories   |
      | get_account       |
      | list_transactions |

  Scenario Outline: Split lines hide the usual fields unless I ask for them
    Given my plan has a split transaction whose second line is a transfer
    When I ask <tool> without a list of fields to leave out
    Then every split line in the reply has every split line field except the ones FIELDS.md says are hidden by default

    Examples:
      | tool                        |
      | get_transaction             |
      | list_transactions           |
      | list_scheduled_transactions |

  Scenario Outline: A split line field I leave out is gone from every split line
    Given my plan has a split transaction whose second line is a transfer
    When I ask <tool> to leave out "category_name"
    Then no split line in the reply has "category_name"
    And every other split line field is in the reply

    Examples:
      | tool                        |
      | get_transaction             |
      | list_transactions           |
      | list_scheduled_transactions |

  Scenario: An empty list shows which split line is a transfer
    Given my plan has a split transaction whose second line is a transfer
    When I ask get_transaction with an empty list of fields to leave out
    Then every split line in the reply has every split line field
    And the second split line shows the account the money moves to

  Scenario: The plan export hides the usual fields in every list it holds
    Given my plan export holds accounts, payees, payee locations, category groups, categories, a month with its categories, a split transaction and a split scheduled transaction
    When I ask get_plan without a list of fields to leave out
    Then every item in the export hides exactly the fields FIELDS.md says its kind hides by default

  Scenario: A field I leave out of the plan export is gone from every list that has it
    Given my plan export holds accounts, payees, payee locations, category groups, categories, a month with its categories, a split transaction and a split scheduled transaction
    When I ask get_plan to leave out "memo"
    Then no item at any level of the export has "memo"
    And every item in the export has every other field

  Scenario: An empty list returns the whole plan export
    Given my plan export holds accounts, payees, payee locations, category groups, categories, a month with its categories, a split transaction and a split scheduled transaction
    When I ask get_plan with an empty list of fields to leave out
    Then every item in the export has every field YNAB sent

  Scenario: A field name that doesn't exist is an error even when there is nothing to list
    Given my plan has no transactions
    When I ask list_transactions to leave out "goal_typo"
    Then I get an error naming "goal_typo"

  Scenario Outline: A field name that doesn't exist stops a change before it is made
    When I <change> and ask to leave out "goal_typo"
    Then I get an error naming "goal_typo"
    And nothing is sent to YNAB

    Examples:
      | change                                        |
      | assign $80 to Groceries for December 2026     |
      | create a transaction                          |
      | update a batch of transactions                |
      | delete a scheduled transaction                |
