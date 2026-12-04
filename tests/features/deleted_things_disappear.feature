Feature: Something deleted is never listed again

  Scenario: A scheduled transaction deleted through the server disappears right away
    Given my scheduled transactions include "Netflix"
    When I delete "Netflix" through the server
    Then my scheduled transactions no longer include "Netflix"

  Scenario: Something deleted in the YNAB app disappears even after a full refresh
    Given the server has listed the payee "Old Gym"
    And "Old Gym" is deleted in the YNAB app
    When the server next refreshes payees from scratch
    Then "Old Gym" is no longer listed

  Scenario: A failed refresh says so clearly
    Given the server has listed my accounts
    When a refresh from scratch fails partway
    Then I get a clear error saying the refresh failed
    And once YNAB answers again, my accounts are listed exactly as YNAB has them

  Scenario: Refreshing one plan never empties another
    Given the server has listed transactions in my family plan and my business plan
    When the business plan is refreshed from scratch
    Then my family plan's transactions are all still listed
