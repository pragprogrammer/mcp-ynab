Feature: get_server_info shows the running version and the cache settings in effect

  Scenario: The version is the one installed
    Given version 1.2.0 of the server is installed
    When I ask for the server info
    Then it says version 1.2.0

  Scenario: The cache settings are the ones in effect
    Given the server runs with its default settings
    When I ask for the server info
    Then it shows where the cache file is
    And it shows every cache time in seconds, exactly as set

  Scenario: A cache time I changed shows up
    Given I set the month detail cache time to 10 seconds
    When I ask for the server info
    Then it shows the month detail cache time as 10 seconds

  Scenario: The API key is never shown
    When I ask for the server info
    Then my YNAB API key appears nowhere in the reply
