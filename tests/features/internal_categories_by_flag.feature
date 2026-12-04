Feature: Spending reports leave out YNAB's own bookkeeping categories

  Scenario Outline: YNAB's internal groups are left out whatever they are called
    Given YNAB marks the group "<group>" as internal
    And it has $200 of activity this month
    When I ask for money flow or spending by category
    Then that $200 is not counted as spending

    Examples:
      | group                    |
      | Credit Card Payments     |
      | Tarjetas de credito      |
      | Internal Master Category |

  Scenario: My own group with a look-alike name is counted
    Given I made my own group called "Credit Card Payments" for card fees
    And YNAB does not mark it as internal
    And it has $300 of activity this month
    When I ask for money flow or spending by category
    Then that $300 is counted as spending

  Scenario: Old months stay right after a category is deleted
    Given a credit card payment category had activity in March 2026 and was deleted since
    When I ask for spending in March 2026
    Then that activity is still left out

  Scenario: Existing installs pick up the flag on their own
    Given the server cached my categories before it knew about YNAB's flag
    When I list categories for the first time after updating
    Then the server refreshes them from scratch once
    And never again after that
