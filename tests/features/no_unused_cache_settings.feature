Feature: Every cache setting the server offers changes how it caches

  Scenario: The server offers no scheduled transaction cache time
    When I look at the settings the server offers
    Then there is no scheduled transaction cache time, because scheduled transactions are refreshed by asking YNAB for changes

  Scenario: An old setting for it doesn't stop the server
    Given my settings still set the scheduled transaction cache time to 600 seconds from an older version
    When the server starts
    Then it starts normally
