from __future__ import annotations

import json
import tempfile
from pathlib import Path

from eqi.cache import CacheStore
from eqi.dilution_schema import DilutionSchema
from eqi.financing_terms_hydration import (
    CacheBasedTextProvider,
    FinancingTermsExtractor,
    ParsedOfferingTerms,
    ParsedRegistrationCapacity,
    run_financing_terms_hydration,
)
from eqi.scoring_shadow import run_scoring_shadow


class FakeTextProvider:
    """Test double for TextProvider."""
    
    def __init__(self, texts: dict[str, str] | None = None) -> None:
        self.texts = texts or {}
    
    def fetch_text(self, accession: str) -> str | None:
        return self.texts.get(accession)


class TestFinancingTermsExtractor:
    """Tests for FinancingTermsExtractor."""
    
    def test_extract_offering_shares_and_price(self) -> None:
        """Test basic extraction of shares offered and price per share."""
        extractor = FinancingTermsExtractor()
        text = "The offering consists of 3,000,000 shares at a price per share of $6.30."
        
        result = extractor.extract_offering_terms(text)
        
        assert result.shares_offered == 3_000_000.0
        assert result.price_per_share == 6.30
        assert result.confidence > 0.0
        assert result.matched_snippets is not None
    
    def test_extract_aggregate_offering_price(self) -> None:
        """Test extraction of aggregate offering price."""
        extractor = FinancingTermsExtractor()
        text = "The aggregate offering price is $100,000,000."
        
        result = extractor.extract_offering_terms(text)
        
        assert result.gross_proceeds == 100_000_000.0
        assert result.confidence > 0.0
    
    def test_extract_up_to_offering_price(self) -> None:
        """Test that 'up to $X in securities' WITH context is now extracted (previously too conservative).
        
        The probe found real examples: "up to $8,000,000 in securities under this ATM program".
        With explicit "in securities" or "in shares" context, this is no longer ambiguous.
        """
        extractor = FinancingTermsExtractor()
        text = "We may issue up to $8,000,000 in securities under this ATM program."
        
        result = extractor.extract_offering_terms(text)
        
        # Now extracts with explicit "in securities" context
        assert result.gross_proceeds == 8_000_000.0
        assert result.confidence > 0.0
    
    def test_extract_up_to_explicit_aggregate_price(self) -> None:
        """Test extraction of explicit 'aggregate offering price' (without bare 'up to').
        
        The aggregate offering price regex captures explicit context like
        "aggregate offering price is $X" or "aggregate offering price of $X".
        Bare "up to" without this explicit context is conservative.
        """
        extractor = FinancingTermsExtractor()
        text = "The aggregate offering price is $100,000,000."
        
        result = extractor.extract_offering_terms(text)
        
        # Explicit aggregate offering price is captured
        assert result.gross_proceeds == 100_000_000.0
        assert result.confidence > 0.0
    
    def test_extract_offering_with_million_multiplier(self) -> None:
        """Test extraction with million multiplier."""
        extractor = FinancingTermsExtractor()
        text = "The aggregate offering price of 100 million dollars."
        
        result = extractor.extract_offering_terms(text)
        
        assert result.gross_proceeds == 100_000_000.0

    def test_extract_offering_aggregate_offering_value(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "The Subscription Rights may purchase shares of common stock with an "
            "aggregate offering value of up to $50.0 million."
        )

        result = extractor.extract_offering_terms(text)

        assert result.gross_proceeds == 50_000_000.0

    def test_extract_offering_aggregate_rights_offering_value(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "The aggregate rights offering value of up to $100 million is expected."

        result = extractor.extract_offering_terms(text)

        assert result.gross_proceeds == 100_000_000.0

    def test_extract_offering_gross_proceeds_before_expenses(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "We expect to receive gross proceeds of approximately $10 million before expenses."

        result = extractor.extract_offering_terms(text)

        assert result.gross_proceeds == 10_000_000.0

    def test_extract_offering_total_public_offering_price_table_row(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "Per Note Total Public offering price 100.000 % $750,000,000 "
            "Underwriting discount 1.000 % $7,500,000 "
            "Proceeds, before expenses, to FMC (1) 99.000 % $742,500,000"
        )

        result = extractor.extract_offering_terms(text)

        assert result.gross_proceeds == 750_000_000.0

    def test_extract_offering_total_public_offering_prices_multi_note_row(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "Per 2031 Note Per 2033 Note Per 2036 Note Per 2046 Note "
            "Total Public offering prices 100.000% 99.783% 100.000% "
            "100.000% $3,798,372,500 Underwriting discounts 0.600% "
            "0.625% 0.650% 0.875% $25,700,000 Proceeds, before "
            "expenses, to Thermo Fisher 99.400% 99.158% 99.350% "
            "99.125% $3,772,672,500"
        )

        result = extractor.extract_offering_terms(text)

        assert result.gross_proceeds == 3_798_372_500.0

    def test_extract_offering_table_row_with_zero_width_separators(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "Per note \u200b \u200b \u200b \u200b Total Public offering price (1) \u200b "
            "99.978 % $ 299,934,000 Underwriting discount \u200b 0.650 % "
            "$ 1,950,000 Proceeds, before expenses, to RLI (1) \u200b "
            "99.328 % $ 297,984,000"
        )

        result = extractor.extract_offering_terms(text)

        assert result.gross_proceeds == 299_934_000.0

    def test_extract_offering_proceeds_to_issuer_before_expenses_table_row(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "Underwriting Discount 0.450 % $2,250,000 "
            "Proceeds to Constellation Brands (before expenses) 99.266 % $496,330,000"
        )

        result = extractor.extract_offering_terms(text)

        assert result.gross_proceeds == 496_330_000.0

    def test_extract_principal_amount_issue_price_pricing_supplement(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "PRICING SUPPLEMENT NO. 4 McDONALD'S CORPORATION Medium-Term Notes "
            "Principal Amount : USD 750,000,000 Issue Price : 99.527% "
            "of the principal amount of the Notes Original Issue Date : August 27, 2025"
        )

        result = extractor.extract_offering_terms(text)

        assert result.gross_proceeds == 746_452_500.0

    def test_extract_public_offering_price_multi_series_note_totals(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "Public Offering Price (1) Underwriting Discount Offering Proceeds "
            "to Pfizer, Before Expenses Per Floating Rate Note 100.000 % "
            "0.200 % 99.800 % Floating Rate Notes Total $ 500,000,000 "
            "$ 1,000,000 $ 499,000,000 Per 2027 Note 99.989 % "
            "0.200 % 99.789 % 2027 Notes Total $ 999,890,000 "
            "$ 2,000,000 $ 997,890,000 Per 2030 Note 99.921 % "
            "0.350 % 99.571 % 2030 Notes Total $ 999,210,000 "
            "$ 3,500,000 $ 995,710,000"
        )

        result = extractor.extract_offering_terms(text)

        assert result.gross_proceeds == 2_499_100_000.0

    def test_extract_fee_table_total_aggregate_offering_price_for_offering_terms(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "CALCULATION OF REGISTRATION FEE Title of Each Class of Securities "
            "to be Registered Amount to be Registered Proposed Maximum Offering "
            "Price per Unit Proposed Maximum Aggregate Offering Price Amount "
            "of Registration Fee(1) 1.500% Notes due 2028 $600,000,000 "
            "99.836% $599,016,000 $65,352.65 2.000% Notes due 2031 "
            "$600,000,000 99.267% $595,602,000 $64,980.18 3.125% "
            "Notes due 2051 $300,000,000 99.982% $299,946,000 "
            "$32,724.11 Total $1,500,000,000 — $1,494,564,000 $163,056.94"
        )

        result = extractor.extract_offering_terms(text)

        assert result.gross_proceeds == 1_494_564_000.0

    def test_extract_offer_and_sale_from_time_to_time_shares(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "This prospectus supplement relates to the offer and sale from time "
            "to time of up to 21,274,829 shares of Class A common stock."
        )

        result = extractor.extract_offering_terms(text)

        assert result.shares_offered == 21_274_829.0

    def test_extract_common_stock_offered_by_selling_shareholders_title(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "PROSPECTUS SUPPLEMENT NO. 2 NATIONAL RESEARCH CORPORATION "
            "14,524,566 Shares of Common Stock Offered by Selling Shareholders"
        )

        result = extractor.extract_offering_terms(text)

        assert result.shares_offered == 14_524_566.0

    def test_tax_gross_proceeds_without_offering_context_is_not_extracted(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "Backup withholding may apply to gross proceeds from a disposition of a note."

        result = extractor.extract_offering_terms(text)

        assert result.gross_proceeds is None
    
    def test_extract_registration_total_shares(self) -> None:
        """Test extraction of total shares registered."""
        extractor = FinancingTermsExtractor()
        text = "A total of 8,736,422 common shares are registered for resale."
        
        result = extractor.extract_registration_capacity(text)
        
        assert result.total_shares_registered == 8_736_422.0
        assert result.confidence > 0.0
    
    def test_extract_maximum_aggregate_offering_price(self) -> None:
        """Test extraction of maximum aggregate offering price (shelf capacity)."""
        extractor = FinancingTermsExtractor()
        text = "The maximum aggregate offering price is $250,000,000."
        
        result = extractor.extract_registration_capacity(text)
        
        assert result.total_dollar_registered == 250_000_000.0
        assert result.total_shares_registered is None

    def test_extract_aggregate_public_offering_price_up_to(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "securities having an aggregate public offering price of up to $100,000,000"

        result = extractor.extract_registration_capacity(text)

        assert result.total_dollar_registered == 100_000_000.0
        assert result.total_shares_registered is None

    def test_extract_aggregate_offering_value_up_to(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "the voting common stock, with an aggregate offering value of up to "
            "$50.0 million (the Aggregate Rights Offering Amount)."
        )

        result = extractor.extract_registration_capacity(text)

        assert result.total_dollar_registered == 50_000_000.0
        assert result.total_shares_registered is None

    def test_extract_total_primary_offering_from_fee_table_text(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "CALCULATION OF REGISTRATION FEE Title of each class of securities "
            "to be registered Amount to be registered Proposed maximum aggregate "
            "offering price Amount of registration fee Primary Offering: Debt "
            "Securities Common Stock Preferred Stock Warrants Total Primary "
            "Offering $150,000,000 $13,905 Secondary Offering: Common Stock."
        )

        result = extractor.extract_registration_capacity(text)

        assert result.total_dollar_registered == 150_000_000.0
        assert result.total_shares_registered is None

    def test_extract_maximum_aggregate_offering_price_from_fee_table_row(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "CALCULATION OF REGISTRATION FEE Title of each Class of Securities "
            "to be Registered Maximum Aggregate Offering Price Amount of Registration Fee "
            "2.800% Senior Notes due 2031 $300,000,000 $32,730"
        )

        result = extractor.extract_registration_capacity(text)

        assert result.total_dollar_registered == 300_000_000.0
        assert result.total_shares_registered is None

    def test_extract_maximum_aggregate_offering_amount_from_fee_table_row(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "CALCULATION OF FILING FEE TABLES Newly Registered Securities "
            "Security Type Security Class Title Fee Calculation Rule Amount "
            "Registered Proposed Maximum Offering Price Per Unit Maximum "
            "Aggregate Offering Amount Amount of Registration Fee Common Stock "
            "Rule 457(o) $100,000,000 $10,910"
        )

        result = extractor.extract_registration_capacity(text)

        assert result.total_dollar_registered == 100_000_000.0
        assert result.total_shares_registered is None

    def test_extract_fee_table_aggregate_capacity_ignores_per_unit_price(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "CALCULATION OF FILING FEE TABLES Newly Registered Securities "
            "Security Type Security Class Title Fee Calculation Rule Amount "
            "Registered Proposed Maximum Offering Price Per Unit Maximum "
            "Aggregate Offering Price Fee Rate Amount of Registration Fee "
            "Fees to Be Paid Equity Common Stock Rule 457(o) 40,020,000 "
            "$27.00 $1,080,540,000 0.00015310 $165,430.67"
        )

        result = extractor.extract_registration_capacity(text)

        assert result.total_dollar_registered == 1_080_540_000.0
        assert result.total_dollar_registered != 27.0
        assert result.total_shares_registered is None

    def test_extract_fee_table_aggregate_capacity_ignores_par_value_title(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "CALCULATION OF FILING FEE TABLES Newly Registered Securities "
            "Security Type | Security Class Title | Fee Calculation Rule | Amount Registered | "
            "Proposed Maximum Offering Price Per Unit | Maximum Aggregate Offering Price | "
            "Fee Rate | Amount of Registration Fee\n"
            "Fees to Be Paid | Common Stock, par value $0.001 per share | Rule 457(c) | "
            "3,066,670 | $1.50 | $4,600,005.00 | 0.00015310 | $704.26"
        )

        result = extractor.extract_registration_capacity(text)

        assert result.total_dollar_registered == 4_600_005.0
        assert result.total_dollar_registered != 0.001
        assert result.total_shares_registered is None

    def test_extract_fee_table_aggregate_capacity_rejects_merger_proxy_context(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "SCHEDULE 14A proxy statement for a merger transaction. "
            "CALCULATION OF FILING FEE TABLES Newly Registered Securities "
            "Security Type | Security Class Title | Fee Calculation Rule | Amount Registered | "
            "Proposed Maximum Offering Price Per Unit | Maximum Aggregate Offering Price | "
            "Fee Rate | Amount of Registration Fee\n"
            "Fees to Be Paid | Common Stock, par value $0.75 per share | Rule 457(f) | "
            "410,187 | $148.73 | $61,007,112.51 | 0.00015310 | $9,340.19"
        )

        result = extractor.extract_registration_capacity(text)

        assert result.total_dollar_registered is None
        assert result.total_shares_registered is None

    def test_extract_fee_table_aggregate_capacity_drops_component_rows_with_no_separate_fee(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "CALCULATION OF FILING FEE TABLES Newly Registered Securities "
            "Security Type | Security Class Title | Fee Calculation Rule | Maximum Aggregate Offering Amount | "
            "Amount of Registration Fee\n"
            "Fees to Be Paid | Units | Rule 457(o) | $25,000,000 | $3,827.50\n"
            "Fees to Be Paid | Common Stock included as part of the units | Rule 457(g) | — | "
            "No separate fee is required pursuant to Rule 457(g)"
        )

        result = extractor.extract_registration_capacity(text)

        assert result.total_dollar_registered == 25_000_000.0
        assert result.total_shares_registered is None

    def test_extract_fee_table_aggregate_capacity_uses_total_row_with_markdown_pipes(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "CALCULATION OF FILING FEE TABLES Newly Registered Securities\n"
            "| Security Type | Security Class Title | Fee Calculation Rule | "
            "Maximum Aggregate Offering Price | Amount of Registration Fee |\n"
            "| Fees to Be Paid | Common Stock | Rule 457(o) | $10,000,000 | $1,531 |\n"
            "| Total | | | $10,000,000 | $1,531 |"
        )

        result = extractor.extract_registration_capacity(text)

        assert result.total_dollar_registered == 10_000_000.0
        assert result.total_dollar_registered != 20_000_000.0
        assert result.total_shares_registered is None

    def test_extract_total_capacity_from_fee_table_total_row(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "CALCULATION OF REGISTRATION FEE Title of Each Class of Securities "
            "to Be Registered Amount to Be Registered Proposed Maximum Offering "
            "Price Per Security Proposed Maximum Aggregate Offering Price "
            "Amount of Registration Fee Common Stock Preferred Stock Debt "
            "Securities Warrants Purchase Contracts Rights Units Total \u200b "
            "\u200b \u200b \u200b \u200b \u200b $50,000,000 \u200b \u200b $4,635"
        )

        result = extractor.extract_registration_capacity(text)

        assert result.total_dollar_registered == 50_000_000.0
        assert result.total_shares_registered is None

    def test_extract_shelf_registration_total_value(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "Under this shelf registration statement process, we may offer shares "
            "of our common stock, preferred stock, debt securities, warrants, "
            "purchase contracts, and units, with a total value of up to $300,000,000."
        )

        result = extractor.extract_registration_capacity(text)

        assert result.total_dollar_registered == 300_000_000.0
        assert result.total_shares_registered is None

    def test_extract_dollar_remaining_available(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "$62,040,126 remains available for issuance under the shelf registration statement."

        result = extractor.extract_registration_capacity(text)

        assert result.dollar_remaining == 62_040_126.0
        assert result.total_shares_registered is None

    def test_share_counts_do_not_populate_dollar_fields(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "A total of 8,736,422 common shares are registered for resale."

        result = extractor.extract_registration_capacity(text)

        assert result.total_shares_registered == 8_736_422.0
        assert result.total_dollar_registered is None
        assert result.dollar_remaining is None
    
    def test_extract_resale_shelf_shares(self) -> None:
        """Test extraction of resale shelf shares."""
        extractor = FinancingTermsExtractor()
        text = (
            "We are registering for resale of 8,736,422 common shares issuable upon "
            "exercise of warrants."
        )
        
        result = extractor.extract_registration_capacity(text)
        
        assert result.total_shares_registered == 8_736_422.0

    def test_extract_resale_basis_aggregate_common_stock_shares(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "The Selling Stockholders are offering on a resale basis an aggregate "
            "of up to 25,531,228 shares of common stock, par value $0.01 per share."
        )

        result = extractor.extract_registration_capacity(text)

        assert result.total_shares_registered == 25_531_228.0

    def test_extract_common_stock_shares_pursuant_to_registration_statement(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "In addition, up to 5,000,000 shares of the registrant's common stock "
            "may be sold pursuant to this registration statement by the selling shareholders."
        )

        result = extractor.extract_registration_capacity(text)

        assert result.total_shares_registered == 5_000_000.0

    def test_reject_prospectus_supplement_offering_shares_as_registration_capacity(self) -> None:
        extractor = FinancingTermsExtractor()
        texts = (
            (
                "Document Filed Pursuant to Rule 424(b)(2) Registration No. 333-248139 "
                "PROSPECTUS SUPPLEMENT (To Prospectus dated August 31, 2020) "
                "1,428,600 Shares Common Stock We are offering 1,428,600 shares "
                "of our common stock, par value $0.05 per share."
            ),
            (
                "Filed pursuant to Rule 424(b)(5) Registration No. 333-251652 "
                "We are offering 1,100,000 shares of common stock of Sanara MedTech Inc. "
                "Our common stock is currently listed on The Nasdaq Capital Market."
            ),
        )

        results = [extractor.extract_registration_capacity(text) for text in texts]

        assert [result.total_shares_registered for result in results] == [None, None]
    
    def test_empty_text_returns_zero_confidence(self) -> None:
        """Test that empty text returns zero confidence."""
        extractor = FinancingTermsExtractor()
        
        offering_result = extractor.extract_offering_terms("")
        registration_result = extractor.extract_registration_capacity("")
        
        assert offering_result.confidence == 0.0
        assert offering_result.shares_offered is None
        assert registration_result.confidence == 0.0
        assert registration_result.total_shares_registered is None
    
    def test_confidence_increases_with_more_fields(self) -> None:
        """Test that confidence increases when more fields are found."""
        extractor = FinancingTermsExtractor()
        
        text_one_field = "The offering of 1,000,000 shares."
        result_one = extractor.extract_offering_terms(text_one_field)
        
        text_two_fields = "The offering of 1,000,000 shares at $5.00 per share."
        result_two = extractor.extract_offering_terms(text_two_fields)
        
        text_three_fields = (
            "The offering of 1,000,000 shares at $5.00 per share. "
            "The aggregate offering price is $5,000,000."
        )
        result_three = extractor.extract_offering_terms(text_three_fields)
        
        assert result_two.confidence > result_one.confidence
        assert result_three.confidence > result_two.confidence
    
    def test_extract_up_to_with_securities_context(self) -> None:
        """Test that 'up to $X in securities' WITH dollar sign AND securities context is extracted."""
        extractor = FinancingTermsExtractor()
        # Real example from probe: ATM program dollar cap
        text = "We may issue up to $8,000,000 in securities under this at-the-market program."
        
        result = extractor.extract_offering_terms(text)
        
        # Should extract because: (1) dollar sign, (2) "in securities" context
        assert result.gross_proceeds == 8_000_000.0
        assert result.confidence > 0.0
    
    def test_extract_up_to_shares_no_dollars(self) -> None:
        """Test that 'up to X common shares' without dollar context is NOT extracted as proceeds."""
        extractor = FinancingTermsExtractor()
        # Warrant or share count - no dollar sign
        text = "Warrants to Purchase up to 11,300,000 common shares at $2.50 per share."
        
        result = extractor.extract_offering_terms(text)
        
        # Should NOT extract: no "in securities" context, and count has no dollar sign
        assert result.gross_proceeds is None
        assert result.shares_offered is None
        assert result.price_per_share is None
        assert result.confidence == 0.0

    def test_warrant_exercise_price_per_share_is_not_offering_price(self) -> None:
        """Exercise-price wording must never hydrate offering price-per-share fields."""
        extractor = FinancingTermsExtractor()
        text = (
            "The warrants have an exercise price per share of $2.50. "
            "Warrant exercise price per share of $2.50 applies to holders."
        )

        result = extractor.extract_offering_terms(text)

        assert result.shares_offered is None
        assert result.gross_proceeds is None
        assert result.price_per_share is None
        assert result.confidence == 0.0

    def test_extract_warrant_underlying_warrants_to_purchase_up_to(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "Warrants to Purchase up to 11,300,000 Common Shares"

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying == 11_300_000.0
        assert result.confidence > 0.0

    def test_extract_warrant_underlying_title_shares_of_common_stock(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "Warrants to Purchase 928,127 Shares of Common Stock"

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying == 928_127.0
        assert result.confidence > 0.0

    def test_extract_warrant_underlying_issued_aggregate_common_stock(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "The company issued five-year warrants to purchase an aggregate of 399,996 shares of common stock."

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying == 399_996.0
        assert result.confidence > 0.0

    def test_extract_warrant_underlying_warrants_to_purchase_common_stock(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "warrants to purchase 1,234,567 shares of common stock"

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying == 1_234_567.0
        assert result.confidence > 0.0

    def test_extract_warrant_underlying_issuable_upon_exercise(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "8,736,422 common shares issuable upon exercise of warrants"

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying == 8_736_422.0
        assert result.confidence > 0.0

    def test_extract_warrant_underlying_common_stock_underlying_warrants(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "3,400,000 shares of common stock underlying the common warrants."

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying == 3_400_000.0
        assert result.confidence > 0.0

    def test_extract_warrant_underlying_immediate_exercise(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "4,368,211 shares issuable upon the immediate exercise of existing warrants"

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying == 4_368_211.0
        assert result.confidence > 0.0

    def test_extract_warrant_underlying_rejects_registered_shares_phrase(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "A total of 8,736,422 common shares are registered for resale."

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying is None
        assert result.confidence == 0.0

    def test_extract_warrant_underlying_rejects_offering_phrase(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "The offering consists of 3,000,000 common shares at a price per share of $6.30."

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying is None
        assert result.confidence == 0.0

    def test_extract_warrant_underlying_rejects_aggregate_offering_price(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "The maximum aggregate offering price is $250,000,000."

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying is None
        assert result.confidence == 0.0

    def test_extract_warrant_underlying_rejects_exercise_price_only(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "Warrants have an exercise price per share of $2.50."

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying is None
        assert result.confidence == 0.0

    def test_extract_warrant_underlying_rejects_bare_share_count(self) -> None:
        extractor = FinancingTermsExtractor()
        text = "11,300,000 common shares"

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying is None
        assert result.confidence == 0.0

    def test_extract_warrant_underlying_fails_closed_on_ambiguous_multiple_values(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "Warrants to Purchase up to 11,300,000 Common Shares. "
            "8,736,422 common shares issuable upon exercise of warrants."
        )

        result = extractor.extract_warrant_underlying(text)

        # Priority bucket 1 wins over lower-priority bucket 3 values.
        assert result.shares_underlying == 11_300_000.0
        assert result.confidence > 0.0

    def test_extract_warrant_underlying_fails_closed_on_ambiguous_values_within_bucket(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "Warrants to Purchase up to 11,300,000 Common Shares. "
            "Warrants to Purchase up to 2,000,000 Common Shares."
        )

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying is None
        assert result.confidence == 0.0

    def test_extract_warrant_underlying_real_any_snippet_uses_strong_phrase(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "Warrants to Purchase up to 11,300,000 Common Shares. "
            "Elsewhere this filing references 2,000,000 and 111,563 in other warrant contexts."
        )

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying == 11_300_000.0

    def test_extract_warrant_underlying_any_strong_title_ignores_lower_priority_body_matches(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "Warrants to Purchase up to 11,300,000 Common Shares\n"
            "... warrants to purchase 111,563 shares ...\n"
            "... warrants to purchase 2,000,000 shares ...\n"
            "... warrants to purchase 31,000 shares ..."
        )

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying == 11_300_000.0
        assert result.confidence > 0.0

    def test_extract_warrant_underlying_real_vel_exercisable_phrase(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "warrants (the “Warrants”) exercisable for up to 3,013,125 shares of our common stock"
        )

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying == 3_013_125.0

    def test_extract_warrant_underlying_real_vel_aggregate_phrase(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "warrants (the “Warrants”) to purchase an aggregate of 3,013,125 shares of our common stock"
        )

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying == 3_013_125.0

    def test_extract_warrant_underlying_real_inmb_issuable_outstanding_phrase(self) -> None:
        extractor = FinancingTermsExtractor()
        text = (
            "1,955,922 shares of our common stock issuable upon the exercise of warrants outstanding"
        )

        result = extractor.extract_warrant_underlying(text)

        assert result.shares_underlying == 1_955_922.0


class TestFinancingTermsHydrationBounded:
    """Tests for bounded hydration enforcement."""
    
    def test_raises_on_unbounded_selection(self) -> None:
        """Test that unbounded selection raises an error."""
        with tempfile.TemporaryDirectory() as tmpdir:
            schema = DilutionSchema(f"{tmpdir}/test.db")
            provider = FakeTextProvider()
            
            try:
                # No ciks, no accessions, no max_ciks
                run_financing_terms_hydration(
                    schema=schema,
                    text_provider=provider,
                    dry_run=True,
                )
                assert False, "Should have raised ValueError"
            except ValueError as e:
                assert "requires ciks, accessions, or positive max_ciks" in str(e)
            finally:
                schema.close()


class TestScoringGateIntegration:
    """Tests for actual scoring-shadow missing-input gate integration."""
    
    def test_scoring_shadow_offering_terms_missing_clears_after_hydration(self) -> None:
        """Test that offering_terms_missing disappears from scoring_shadow raw_inputs_json
        after financing terms are hydrated.
        
        This simulates the real scoring-shadow behavior where raw_inputs_json tracks
        which inputs are missing for the missing-inputs gate.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = f"{tmpdir}/test.db"
            schema = DilutionSchema(db_path)
            cache = CacheStore(f"{tmpdir}/cache.db")
            
            try:
                cik = "0001234567"
                
                schema.insert_dilution_score(
                    cik=cik,
                    ticker="TEST",
                    sub_scores={"offering_ability": 0.5},
                    rating="MEDIUM",
                    score_version_id="v1.0",
                    weights_json="{}",
                    raw_inputs_json=json.dumps({"shares_outstanding": 10_000_000.0}),
                )

                schema.insert_issuer_state(
                    cik=cik,
                    ticker="TEST",
                    state_data={
                        "shares_outstanding": 10_000_000.0,
                        "cash_on_hand": 50_000_000.0,
                        "burn_rate": 1_000_000.0,
                        "cash_runway_months": 50.0,
                    },
                )
                
                # Insert offering with null terms
                offering_id = schema.insert_offering(
                    cik=cik,
                    ticker="TEST",
                    accession="0001234567-25-000001",
                    form_type="424B5",
                    filed_date="2025-01-01",
                    status="active",
                )
                
                cache.insert_filing_event({
                    "accession": "0001234567-25-000001",
                    "cik": cik,
                    "form_type": "424B5",
                    "filed_date": "2025-01-01",
                })
                
                before_shadow = run_scoring_shadow(schema=schema, ciks=[cik], max_ciks=1)
                assert "offering_terms_missing" in before_shadow.results[0].missing_inputs
                
                # Hydrate offering with terms
                provider = FakeTextProvider({
                    "0001234567-25-000001": (
                        "The offering consists of 3,000,000 common shares "
                        "at a price per share of $6.30."
                    )
                })
                
                result = run_financing_terms_hydration(
                    schema=schema,
                    text_provider=provider,
                    cache=cache,
                    ciks=[cik],
                    max_ciks=1,
                    dry_run=False,
                )
                
                # Verify offering was updated
                assert result["results"][0]["offering_terms_updated"] is True
                offering_after = schema.get_offering_by_id(offering_id)
                assert offering_after["shares_offered"] == 3_000_000.0
                assert offering_after["price_per_share"] == 6.30
                
                after_shadow = run_scoring_shadow(schema=schema, ciks=[cik], max_ciks=1)
                assert "offering_terms_missing" not in after_shadow.results[0].missing_inputs
                assert before_shadow.before_score_rows == after_shadow.before_score_rows
                assert before_shadow.after_score_rows == after_shadow.after_score_rows
                assert before_shadow.before_score_fingerprints == after_shadow.before_score_fingerprints
                assert before_shadow.after_score_fingerprints == after_shadow.after_score_fingerprints
            
            finally:
                schema.close()
                cache.close()
    
    def test_scoring_shadow_registration_capacity_missing_clears_after_hydration(self) -> None:
        """Test that registration_capacity_missing disappears after hydration.
        
        Demonstrates the scoring-shadow missing-input gate clearing when
        registration capacity fields are populated.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = f"{tmpdir}/test.db"
            schema = DilutionSchema(db_path)
            cache = CacheStore(f"{tmpdir}/cache.db")
            
            try:
                cik = "0001234567"
                
                schema.insert_dilution_score(
                    cik=cik,
                    ticker="TEST",
                    sub_scores={"offering_ability": 0.5},
                    rating="MEDIUM",
                    score_version_id="v1.0",
                    weights_json="{}",
                    raw_inputs_json=json.dumps({"shares_outstanding": 10_000_000.0}),
                )

                schema.insert_issuer_state(
                    cik=cik,
                    ticker="TEST",
                    state_data={
                        "shares_outstanding": 10_000_000.0,
                        "cash_on_hand": 50_000_000.0,
                        "burn_rate": 1_000_000.0,
                        "cash_runway_months": 50.0,
                    },
                )
                
                # Insert registration with null capacity
                reg_id = schema.insert_registration(
                    cik=cik,
                    ticker="TEST",
                    accession="0001234567-25-000002",
                    form_type="S-3",
                    filed_date="2025-01-15",
                    status="active",
                )
                
                cache.insert_filing_event({
                    "accession": "0001234567-25-000002",
                    "cik": cik,
                    "form_type": "S-3",
                    "filed_date": "2025-01-15",
                })
                
                before_shadow = run_scoring_shadow(schema=schema, ciks=[cik], max_ciks=1)
                assert "registration_capacity_missing" in before_shadow.results[0].missing_inputs
                
                # Hydrate registration with capacity
                provider = FakeTextProvider({
                    "0001234567-25-000002": (
                        "A total of 8,736,422 common shares are registered for resale."
                    )
                })
                
                result = run_financing_terms_hydration(
                    schema=schema,
                    text_provider=provider,
                    cache=cache,
                    ciks=[cik],
                    max_ciks=1,
                    dry_run=False,
                )
                
                # Verify registration was updated
                assert result["results"][0]["registration_capacity_updated"] is True
                reg_after = schema.get_registration_by_id(reg_id)
                assert reg_after["total_shares_registered"] == 8_736_422.0
                
                after_shadow = run_scoring_shadow(schema=schema, ciks=[cik], max_ciks=1)
                assert "registration_capacity_missing" not in after_shadow.results[0].missing_inputs
                assert before_shadow.before_score_rows == after_shadow.before_score_rows
                assert before_shadow.after_score_rows == after_shadow.after_score_rows
                assert before_shadow.before_score_fingerprints == after_shadow.before_score_fingerprints
                assert before_shadow.after_score_fingerprints == after_shadow.after_score_fingerprints
            
            finally:
                schema.close()
                cache.close()

    def test_scoring_shadow_registration_capacity_missing_clears_after_dollar_hydration(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = f"{tmpdir}/test.db"
            schema = DilutionSchema(db_path)
            cache = CacheStore(f"{tmpdir}/cache.db")

            try:
                cik = "0001234567"
                schema.insert_dilution_score(
                    cik=cik,
                    ticker="TEST",
                    sub_scores={"offering_ability": 0.5},
                    rating="MEDIUM",
                    score_version_id="v1.0",
                    weights_json="{}",
                    raw_inputs_json=json.dumps({"shares_outstanding": 10_000_000.0}),
                )
                schema.insert_issuer_state(
                    cik=cik,
                    ticker="TEST",
                    state_data={
                        "shares_outstanding": 10_000_000.0,
                        "cash_on_hand": 50_000_000.0,
                        "burn_rate": 1_000_000.0,
                    },
                )
                reg_id = schema.insert_registration(
                    cik=cik,
                    ticker="TEST",
                    accession="0001234567-25-000010",
                    form_type="S-3",
                    filed_date="2025-01-15",
                    status="active",
                )
                cache.insert_filing_event(
                    {
                        "accession": "0001234567-25-000010",
                        "cik": cik,
                        "form_type": "S-3",
                        "filed_date": "2025-01-15",
                    }
                )

                before_shadow = run_scoring_shadow(schema=schema, ciks=[cik], max_ciks=1)
                assert "registration_capacity_missing" in before_shadow.results[0].missing_inputs
                before_score_count = schema._conn.execute("SELECT COUNT(*) AS cnt FROM dilution_scores").fetchone()["cnt"]

                provider = FakeTextProvider(
                    {
                        "0001234567-25-000010": "The maximum aggregate offering price is $250,000,000. $62,040,126 remains available.",
                    }
                )
                result = run_financing_terms_hydration(
                    schema=schema,
                    text_provider=provider,
                    cache=cache,
                    ciks=[cik],
                    max_ciks=1,
                    dry_run=False,
                )

                assert result["results"][0]["registration_capacity_updated"] is True
                reg_after = schema.get_registration_by_id(reg_id)
                assert reg_after["total_shares_registered"] is None
                assert reg_after["shares_remaining"] is None
                assert reg_after["total_dollar_registered"] == 250_000_000.0
                assert reg_after["dollar_remaining"] == 62_040_126.0

                after_shadow = run_scoring_shadow(schema=schema, ciks=[cik], max_ciks=1)
                after_score_count = schema._conn.execute("SELECT COUNT(*) AS cnt FROM dilution_scores").fetchone()["cnt"]
                assert "registration_capacity_missing" not in after_shadow.results[0].missing_inputs
                assert before_score_count == after_score_count
            finally:
                schema.close()
                cache.close()

    def test_scoring_shadow_warrant_underlying_missing_clears_after_hydration(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = f"{tmpdir}/test.db"
            schema = DilutionSchema(db_path)
            cache = CacheStore(f"{tmpdir}/cache.db")
            try:
                cik = "0001234567"
                schema.insert_dilution_score(
                    cik=cik,
                    ticker="TEST",
                    sub_scores={"offering_ability": 0.5},
                    rating="MEDIUM",
                    score_version_id="v1.0",
                    weights_json="{}",
                    raw_inputs_json=json.dumps({"shares_outstanding": 10_000_000.0}),
                )
                schema.insert_issuer_state(
                    cik=cik,
                    ticker="TEST",
                    state_data={
                        "shares_outstanding": 10_000_000.0,
                        "cash_on_hand": 10_000_000.0,
                        "burn_rate": 1_000_000.0,
                    },
                )
                warrant_id = schema.insert_warrant(
                    cik=cik,
                    ticker="TEST",
                    accession="0001234567-25-000020",
                    issued_date="2025-01-01",
                    status="ACTIVE",
                )
                assert warrant_id is not None
                cache.insert_filing_event(
                    {
                        "accession": "0001234567-25-000020",
                        "cik": cik,
                        "form_type": "S-1",
                        "filed_date": "2025-01-01",
                    }
                )

                before = run_scoring_shadow(schema=schema, ciks=[cik], max_ciks=1)
                assert "warrant_underlying_missing" in before.results[0].missing_inputs

                result = run_financing_terms_hydration(
                    schema=schema,
                    text_provider=FakeTextProvider(
                        {"0001234567-25-000020": "Warrants to Purchase up to 11,300,000 Common Shares"}
                    ),
                    cache=cache,
                    ciks=[cik],
                    max_ciks=1,
                    dry_run=False,
                )
                assert result["results"][0]["warrant_underlying_updated"] is True

                after = run_scoring_shadow(schema=schema, ciks=[cik], max_ciks=1)
                assert "warrant_underlying_missing" not in after.results[0].missing_inputs
                assert before.before_score_rows == after.before_score_rows
                assert before.after_score_rows == after.after_score_rows
                assert before.before_score_fingerprints == after.before_score_fingerprints
                assert before.after_score_fingerprints == after.after_score_fingerprints
            finally:
                schema.close()
                cache.close()
    
    def test_actual_run_writes_to_database(self) -> None:
        """Test that actual run writes updates to database."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = f"{tmpdir}/test.db"
            schema = DilutionSchema(db_path)
            cache = CacheStore(f"{tmpdir}/cache.db")
            
            try:
                # Insert test data
                offering_id = schema.insert_offering(
                    cik="0001234567",
                    ticker="TEST",
                    accession="0001234567-25-000001",
                    form_type="424B5",
                    filed_date="2025-01-01",
                    status="active",
                )
                
                # Insert filing event
                cache.insert_filing_event({
                    "accession": "0001234567-25-000001",
                    "cik": "0001234567",
                    "form_type": "424B5",
                    "filed_date": "2025-01-01",
                })
                
                provider = FakeTextProvider({
                    "0001234567-25-000001": "Offering of 1,000,000 shares at $5.00 per share."
                })
                
                # Run in actual mode
                result = run_financing_terms_hydration(
                    schema=schema,
                    text_provider=provider,
                    cache=cache,
                    ciks=["0001234567"],
                    max_ciks=1,
                    dry_run=False,
                )
                
                # Verify writes
                assert result["dry_run"] is False
                offering = schema.get_offering_by_id(offering_id)
                assert offering["shares_offered"] == 1_000_000.0
                assert offering["price_per_share"] == 5.0
            
            finally:
                schema.close()
                cache.close()


class TestFinancingTermsHydrationIdempotence:
    """Tests for idempotence and no-op behavior."""
    
    def test_hydration_is_idempotent(self) -> None:
        """Test that running hydration twice produces same results."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = f"{tmpdir}/test.db"
            schema = DilutionSchema(db_path)
            cache = CacheStore(f"{tmpdir}/cache.db")
            
            try:
                # Insert test data
                offering_id = schema.insert_offering(
                    cik="0001234567",
                    ticker="TEST",
                    accession="0001234567-25-000001",
                    form_type="424B5",
                    filed_date="2025-01-01",
                    status="active",
                )
                
                cache.insert_filing_event({
                    "accession": "0001234567-25-000001",
                    "cik": "0001234567",
                    "form_type": "424B5",
                    "filed_date": "2025-01-01",
                })
                
                provider = FakeTextProvider({
                    "0001234567-25-000001": "Offering of 1,000,000 shares at $5.00 per share."
                })
                
                # First run
                run_financing_terms_hydration(
                    schema=schema,
                    text_provider=provider,
                    cache=cache,
                    ciks=["0001234567"],
                    max_ciks=1,
                    dry_run=False,
                )
                
                offering_after_first = schema.get_offering_by_id(offering_id)
                updated_at_1 = offering_after_first["updated_at"]
                
                # Second run (should be no-op since fields already populated)
                run_financing_terms_hydration(
                    schema=schema,
                    text_provider=provider,
                    cache=cache,
                    ciks=["0001234567"],
                    max_ciks=1,
                    dry_run=False,
                )
                
                offering_after_second = schema.get_offering_by_id(offering_id)
                
                # Values should be the same (idempotent)
                assert offering_after_second["shares_offered"] == offering_after_first["shares_offered"]
                assert offering_after_second["price_per_share"] == offering_after_first["price_per_share"]
            
            finally:
                schema.close()
                cache.close()


class TestFinancingTermsHydrationProvenance:
    """Tests for provenance tracking."""
    
    def test_provenance_json_structure(self) -> None:
        """Test that provenance JSON has correct structure and is persisted to DB."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = f"{tmpdir}/test.db"
            schema = DilutionSchema(db_path)
            cache = CacheStore(f"{tmpdir}/cache.db")
            
            try:
                # Insert test data
                offering_id = schema.insert_offering(
                    cik="0001234567",
                    ticker="TEST",
                    accession="0001234567-25-000001",
                    form_type="424B5",
                    filed_date="2025-01-01",
                    status="active",
                )
                
                cache.insert_filing_event({
                    "accession": "0001234567-25-000001",
                    "cik": "0001234567",
                    "form_type": "424B5",
                    "filed_date": "2025-01-01",
                })
                
                provider = FakeTextProvider({
                    "0001234567-25-000001": "Offering of 1,000,000 shares at $5.00 per share."
                })
                
                result = run_financing_terms_hydration(
                    schema=schema,
                    text_provider=provider,
                    cache=cache,
                    ciks=["0001234567"],
                    max_ciks=1,
                    dry_run=False,
                )
                
                # Check result structure
                assert len(result["results"]) > 0
                result_item = result["results"][0]
                
                # Should have provenance in result
                assert result_item["provenance_json"] is not None
                prov = json.loads(result_item["provenance_json"])
                
                assert "parser_version" in prov
                assert prov["parser_version"].startswith("financing_terms_hydrator")
                assert prov["source_accession"] == "0001234567-25-000001"
                assert prov["source_form"] == "424B5"
                assert prov["source_filed_date"] == "2025-01-01"
                assert prov["source_type"] == "cached_filing_text"
                assert "extracted_fields" in prov
                assert "matched_snippets" in prov
                assert prov["extracted_fields"].get("shares_offered") == 1_000_000.0
                
                # CRITICAL: Verify provenance is actually persisted to database
                offering_row = schema.get_offering_by_id(offering_id)
                assert offering_row["extracted_facts_json"] is not None
                persisted_prov = json.loads(offering_row["extracted_facts_json"])
                assert persisted_prov["parser_version"].startswith("financing_terms_hydrator")
                assert persisted_prov["extracted_fields"]["shares_offered"] == 1_000_000.0
            
            finally:
                schema.close()
                cache.close()


class TestDilutionScoresUnchanged:
    """Tests that dilution_scores are never mutated."""
    
    def test_dilution_scores_row_count_unchanged(self) -> None:
        """Test that hydration doesn't change dilution_scores row count."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = f"{tmpdir}/test.db"
            schema = DilutionSchema(db_path)
            cache = CacheStore(f"{tmpdir}/cache.db")
            
            try:
                # Insert a dilution score
                schema.insert_dilution_score(
                    cik="0001234567",
                    ticker="TEST",
                    sub_scores={"offering_ability": 0.5},
                    rating="MEDIUM",
                    score_version_id="v1.0",
                    weights_json="{}",
                    raw_inputs_json=None,
                )
                
                before_count = schema._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM dilution_scores"
                ).fetchone()["cnt"]
                
                # Insert offering and run hydration
                schema.insert_offering(
                    cik="0001234567",
                    ticker="TEST",
                    accession="0001234567-25-000001",
                    form_type="424B5",
                    filed_date="2025-01-01",
                    status="active",
                )
                
                cache.insert_filing_event({
                    "accession": "0001234567-25-000001",
                    "cik": "0001234567",
                    "form_type": "424B5",
                    "filed_date": "2025-01-01",
                })
                
                provider = FakeTextProvider({
                    "0001234567-25-000001": "Offering of 1,000,000 shares at $5.00 per share."
                })
                
                run_financing_terms_hydration(
                    schema=schema,
                    text_provider=provider,
                    cache=cache,
                    ciks=["0001234567"],
                    max_ciks=1,
                    dry_run=False,
                )
                
                after_count = schema._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM dilution_scores"
                ).fetchone()["cnt"]
                
                assert before_count == after_count
            
            finally:
                schema.close()
                cache.close()

    def test_dilution_scores_unchanged_for_warrant_hydration(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = f"{tmpdir}/test.db"
            schema = DilutionSchema(db_path)
            cache = CacheStore(f"{tmpdir}/cache.db")

            try:
                schema.insert_dilution_score(
                    cik="0001234567",
                    ticker="TEST",
                    sub_scores={"offering_ability": 0.5},
                    rating="MEDIUM",
                    score_version_id="v1.0",
                    weights_json="{}",
                    raw_inputs_json=None,
                )
                before_count = schema._conn.execute("SELECT COUNT(*) AS cnt FROM dilution_scores").fetchone()["cnt"]

                schema.insert_warrant(
                    cik="0001234567",
                    ticker="TEST",
                    accession="0001234567-25-000011",
                    issued_date="2025-01-01",
                    status="ACTIVE",
                )
                cache.insert_filing_event(
                    {
                        "accession": "0001234567-25-000011",
                        "cik": "0001234567",
                        "form_type": "S-1",
                        "filed_date": "2025-01-01",
                    }
                )
                run_financing_terms_hydration(
                    schema=schema,
                    text_provider=FakeTextProvider(
                        {"0001234567-25-000011": "Warrants to Purchase up to 11,300,000 Common Shares"}
                    ),
                    cache=cache,
                    ciks=["0001234567"],
                    max_ciks=1,
                    dry_run=False,
                )
                after_count = schema._conn.execute("SELECT COUNT(*) AS cnt FROM dilution_scores").fetchone()["cnt"]
                assert before_count == after_count
            finally:
                schema.close()
                cache.close()


class TestWarrantHydrationBehavior:
    def test_dry_run_warrant_no_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            schema = DilutionSchema(f"{tmpdir}/test.db")
            cache = CacheStore(f"{tmpdir}/cache.db")
            try:
                warrant_id = schema.insert_warrant(
                    cik="0001234567",
                    ticker="TEST",
                    accession="0001234567-25-000031",
                    issued_date="2025-01-01",
                    status="ACTIVE",
                )
                assert warrant_id is not None
                cache.insert_filing_event({"accession": "0001234567-25-000031", "cik": "0001234567"})
                result = run_financing_terms_hydration(
                    schema=schema,
                    text_provider=FakeTextProvider({"0001234567-25-000031": "Warrants to Purchase up to 11,300,000 Common Shares"}),
                    cache=cache,
                    ciks=["0001234567"],
                    max_ciks=1,
                    dry_run=True,
                )
                assert result["results"][0]["warrant_underlying_updated"] is True
                row = schema.get_warrant_by_id(int(warrant_id))
                assert row["shares_underlying"] is None
            finally:
                schema.close()
                cache.close()

    def test_actual_warrant_write_and_provenance_and_no_overwrite_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            schema = DilutionSchema(f"{tmpdir}/test.db")
            cache = CacheStore(f"{tmpdir}/cache.db")
            try:
                warrant_id = schema.insert_warrant(
                    cik="0001234567",
                    ticker="TEST",
                    accession="0001234567-25-000032",
                    issued_date="2025-01-01",
                    status="ACTIVE",
                )
                assert warrant_id is not None
                cache.insert_filing_event(
                    {"accession": "0001234567-25-000032", "cik": "0001234567", "form_type": "S-1", "filed_date": "2025-01-01"}
                )
                provider = FakeTextProvider({"0001234567-25-000032": "Warrants to Purchase up to 11,300,000 Common Shares"})

                first = run_financing_terms_hydration(
                    schema=schema,
                    text_provider=provider,
                    cache=cache,
                    ciks=["0001234567"],
                    max_ciks=1,
                    dry_run=False,
                )
                assert first["results"][0]["warrant_underlying_updated"] is True
                row = schema.get_warrant_by_id(int(warrant_id))
                assert row["shares_underlying"] == 11_300_000.0
                assert row["extracted_facts_json"] is not None
                prov = json.loads(row["extracted_facts_json"])
                assert prov["parser_version"] == "warrant_underlying_hydrator_v1"
                assert prov["source_type"] == "cached_filing_text"
                assert prov["extracted_fields"]["shares_underlying"] == 11_300_000.0

                second = run_financing_terms_hydration(
                    schema=schema,
                    text_provider=provider,
                    cache=cache,
                    ciks=["0001234567"],
                    max_ciks=1,
                    dry_run=False,
                )
                assert second["results"][0]["warrant_underlying_updated"] is False
                row2 = schema.get_warrant_by_id(int(warrant_id))
                assert row2["shares_underlying"] == 11_300_000.0

                # No-overwrite check with different subsequent extraction candidate
                third = run_financing_terms_hydration(
                    schema=schema,
                    text_provider=FakeTextProvider({"0001234567-25-000032": "Warrants to Purchase up to 9,999,999 Common Shares"}),
                    cache=cache,
                    ciks=["0001234567"],
                    max_ciks=1,
                    dry_run=False,
                )
                assert third["results"][0]["warrant_underlying_updated"] is False
                row3 = schema.get_warrant_by_id(int(warrant_id))
                assert row3["shares_underlying"] == 11_300_000.0
            finally:
                schema.close()
                cache.close()

    def test_selection_includes_warrant_rows_for_explicit_ciks_and_max_ciks(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            schema = DilutionSchema(f"{tmpdir}/test.db")
            cache = CacheStore(f"{tmpdir}/cache.db")
            try:
                schema.insert_warrant(
                    cik="0001234567",
                    ticker="AAA",
                    accession="0001234567-25-000041",
                    issued_date="2025-01-01",
                    status="ACTIVE",
                )
                cache.insert_filing_event({"accession": "0001234567-25-000041", "cik": "0001234567"})

                by_cik = run_financing_terms_hydration(
                    schema=schema,
                    text_provider=FakeTextProvider({"0001234567-25-000041": "Warrants to Purchase up to 1,000 Common Shares"}),
                    cache=cache,
                    ciks=["0001234567"],
                    max_ciks=1,
                    dry_run=True,
                )
                assert by_cik["selected_accessions"] == 1

                by_max = run_financing_terms_hydration(
                    schema=schema,
                    text_provider=FakeTextProvider({"0001234567-25-000041": "Warrants to Purchase up to 1,000 Common Shares"}),
                    cache=cache,
                    max_ciks=1,
                    dry_run=True,
                )
                assert by_max["selected_accessions"] == 1
            finally:
                schema.close()
                cache.close()


class TestFinancingTermsScoringGate:
    """Tests for integration with scoring-shadow missing-inputs clearing."""
    
    def test_offering_terms_hydration_clears_missing_input_flag(self) -> None:
        """Test that populating offering_terms clears offering_terms_missing semantics.
        
        When an offering has shares_offered, price_per_share, and/or gross_proceeds
        hydrated, the row transitions from "terms missing" to "terms present" state,
        which affects downstream scoring-shadow missing-inputs checking.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = f"{tmpdir}/test.db"
            schema = DilutionSchema(db_path)
            cache = CacheStore(f"{tmpdir}/cache.db")
            
            try:
                # Insert offering with all term fields null (would be "offering_terms_missing")
                offering_id = schema.insert_offering(
                    cik="0001234567",
                    ticker="TEST",
                    accession="0001234567-25-000001",
                    form_type="424B5",
                    filed_date="2025-01-01",
                    status="active",
                )
                
                cache.insert_filing_event({
                    "accession": "0001234567-25-000001",
                    "cik": "0001234567",
                    "form_type": "424B5",
                    "filed_date": "2025-01-01",
                })
                
                # Verify offering has null terms before hydration
                before = schema.get_offering_by_id(offering_id)
                assert before["shares_offered"] is None
                assert before["price_per_share"] is None
                assert before["gross_proceeds"] is None
                
                # Hydrate with text containing offering terms
                provider = FakeTextProvider({
                    "0001234567-25-000001": (
                        "The offering consists of 3,000,000 common shares "
                        "at a price per share of $6.30. "
                        "The aggregate offering price is $18,900,000."
                    )
                })
                
                result = run_financing_terms_hydration(
                    schema=schema,
                    text_provider=provider,
                    cache=cache,
                    ciks=["0001234567"],
                    max_ciks=1,
                    dry_run=False,
                )
                
                # Verify offering now has terms (would clear "offering_terms_missing")
                after = schema.get_offering_by_id(offering_id)
                assert after["shares_offered"] == 3_000_000.0
                assert after["price_per_share"] == 6.30
                assert after["gross_proceeds"] == 18_900_000.0
                assert after["extracted_facts_json"] is not None
                
                # Verify result indicates update
                assert result["results"][0]["offering_terms_updated"] is True
            
            finally:
                schema.close()
                cache.close()
    
    def test_registration_capacity_hydration_clears_missing_input_flag(self) -> None:
        """Test that populating registration_capacity clears registration_capacity_missing.
        
        When a registration row has total_shares_registered hydrated, the row 
        transitions from "capacity missing" to "capacity present" state.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = f"{tmpdir}/test.db"
            schema = DilutionSchema(db_path)
            cache = CacheStore(f"{tmpdir}/cache.db")
            
            try:
                # Insert registration with null capacity
                reg_id = schema.insert_registration(
                    cik="0001234567",
                    ticker="TEST",
                    accession="0001234567-25-000002",
                    form_type="S-3",
                    filed_date="2025-01-15",
                    status="active",
                )
                
                cache.insert_filing_event({
                    "accession": "0001234567-25-000002",
                    "cik": "0001234567",
                    "form_type": "S-3",
                    "filed_date": "2025-01-15",
                })
                
                # Verify registration has null capacity before hydration
                before = schema.get_registration_by_id(reg_id)
                assert before["total_shares_registered"] is None
                
                # Hydrate with text containing registration capacity
                provider = FakeTextProvider({
                    "0001234567-25-000002": (
                        "A total of 8,736,422 common shares are registered "
                        "for resale under this registration statement."
                    )
                })
                
                result = run_financing_terms_hydration(
                    schema=schema,
                    text_provider=provider,
                    cache=cache,
                    ciks=["0001234567"],
                    max_ciks=1,
                    dry_run=False,
                )
                
                # Verify registration now has capacity
                after = schema.get_registration_by_id(reg_id)
                assert after["total_shares_registered"] == 8_736_422.0
                assert after["extracted_facts_json"] is not None
                
                # Verify result indicates update
                assert result["results"][0]["registration_capacity_updated"] is True
            
            finally:
                schema.close()
                cache.close()
