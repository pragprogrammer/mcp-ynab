Feature: A change that names a category that doesn't exist is refused before it reaches YNAB

  Scenario Outline: An unknown category is an error and nothing is saved
    Given my plan has no category with the id "cat-gone"
    When I <change> with the category "cat-gone"
    Then I get an error naming "cat-gone"
    And nothing is sent to YNAB

    Examples:
      | change                                          |
      | create a transaction                            |
      | create a batch of transactions                  |
      | update a transaction                            |
      | update a batch of transactions                  |
      | create a scheduled transaction                  |
      | update a scheduled transaction                  |
      | create a split transaction, on its second line  |

  Scenario: A deleted category counts as unknown
    Given I deleted the category "Old Hobby" in the YNAB app
    When I move a transaction to "Old Hobby"
    Then I get an error naming "Old Hobby"'s id
    And nothing is sent to YNAB

  Scenario: One bad category stops the whole batch
    Given three transactions to recategorize, and the third goes to a deleted category
    When I update all three in one batch
    Then I get an error naming that category and the third transaction
    And none of the three is changed

  Scenario: A category made in the YNAB app a moment ago is accepted
    Given the server has listed my categories
    And I then create the category "Gifts" in the YNAB app
    When I create a transaction in "Gifts"
    Then the transaction is saved in "Gifts"

  Scenario Outline: Categories that exist are accepted
    When I create a transaction in <category>
    Then the transaction is saved in <category>

    Examples:
      | category          |
      | Groceries         |
      | a hidden category |
      | Ready to Assign   |

  Scenario: Leaving the category alone or clearing it still works
    When I change only a transaction's memo
    And I clear another transaction's category
    Then both changes are saved
