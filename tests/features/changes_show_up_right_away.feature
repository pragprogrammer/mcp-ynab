Feature: A change made through the server is visible on the very next read

  Scenario: A new assigned amount shows up immediately
    Given the server has already shown December 2026 with Groceries at $0 assigned
    When I assign $80 to Groceries for December 2026 through the server
    Then the next read of December 2026 shows Groceries at $80 assigned

  Scenario: Changing one month refreshes the other months too
    Given the server has already shown March and April 2026
    When I change an assigned amount in March 2026
    Then the next read of April 2026 comes fresh from YNAB, because balances carry forward

  Scenario: A new transaction shows up in every list and balance right away
    Given the server has already shown the month's transactions, an account and a category
    When I create a transaction in that account and category
    Then the month's transaction list includes it
    And the account balance and the category activity come fresh from YNAB

  Scenario: Changing one side of a transfer refreshes the other side
    Given the server has already shown both sides of a transfer
    When I change one side
    Then the next read of the other side comes fresh from YNAB

  Scenario: Renaming a payee refreshes the transactions that show its name
    Given the server has already shown transactions for a payee
    When I rename that payee through the server
    Then the next read of those transactions shows the new name

  Scenario: The full plan export is refreshed after any change
    Given the server has already shown the full plan export
    When I make any change through the server
    Then the next plan export comes fresh from YNAB

  Scenario: A change to one plan never clears another plan
    Given the server has already shown data for my family plan and my business plan
    When I make a change in the business plan
    Then the family plan's data is still served without asking YNAB again
