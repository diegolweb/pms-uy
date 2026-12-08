"""Las nacionalidades que guarda Kamra (2.8.6) y el país (ISO 3166-1) de cada una (HR-433).

Kamra guarda en `Guest.nationality` y `Stay Occupant.nationality` el gentilicio de su lista («Argentine»): la de
`vendor/kamra/frontend/src/lib/nationalities.ts` (`NATIONALITIES`, [gentilicio, país]), que además pasa a gentilicio el
nombre de país que se teclee. Este mapa sale de esa lista: el país, por su código en `frappe/geo/country_info.json`, y
los 16 que Frappe nombra de otro modo («Bolivia, Plurinational State of»…), a mano. `tests/unit/fiscal/test_model.py`
comprueba que cubre la lista entera: si una subida de Kamra la cambia, la prueba lo dice."""

DEMONYMS = {
	"Afghan": "AF", "Albanian": "AL", "Algerian": "DZ", "American": "US", "Andorran": "AD", "Angolan": "AO",
	"Antiguan": "AG", "Argentine": "AR", "Armenian": "AM", "Australian": "AU", "Austrian": "AT", "Azerbaijani": "AZ",
	"Bahamian": "BS", "Bahraini": "BH", "Bangladeshi": "BD", "Barbadian": "BB", "Belarusian": "BY", "Belgian": "BE",
	"Belizean": "BZ", "Beninese": "BJ", "Bhutanese": "BT", "Bolivian": "BO", "Bosnian": "BA", "Botswanan": "BW",
	"Brazilian": "BR", "British": "GB", "Bruneian": "BN", "Bulgarian": "BG", "Burkinabe": "BF", "Burmese": "MM",
	"Burundian": "BI", "Cambodian": "KH", "Cameroonian": "CM", "Canadian": "CA", "Cape Verdean": "CV",
	"Central African": "CF", "Chadian": "TD", "Chilean": "CL", "Chinese": "CN", "Colombian": "CO", "Comorian": "KM",
	"Congolese": "CG", "Congolese (DRC)": "CD", "Costa Rican": "CR", "Croatian": "HR", "Cuban": "CU", "Cypriot": "CY",
	"Czech": "CZ", "Danish": "DK", "Djiboutian": "DJ", "Dominican": "DO", "Dominican (Dominica)": "DM", "Dutch": "NL",
	"East Timorese": "TL", "Ecuadorian": "EC", "Egyptian": "EG", "Emirati": "AE", "Equatorial Guinean": "GQ",
	"Eritrean": "ER", "Estonian": "EE", "Ethiopian": "ET", "Fijian": "FJ", "Filipino": "PH", "Finnish": "FI",
	"French": "FR", "Gabonese": "GA", "Gambian": "GM", "Georgian": "GE", "German": "DE", "Ghanaian": "GH",
	"Greek": "GR", "Grenadian": "GD", "Guatemalan": "GT", "Guinea-Bissauan": "GW", "Guinean": "GN", "Guyanese": "GY",
	"Haitian": "HT", "Honduran": "HN", "Hong Konger": "HK", "Hungarian": "HU", "I-Kiribati": "KI", "Icelandic": "IS",
	"Indian": "IN", "Indonesian": "ID", "Iranian": "IR", "Iraqi": "IQ", "Irish": "IE", "Israeli": "IL",
	"Italian": "IT", "Ivorian": "CI", "Jamaican": "JM", "Japanese": "JP", "Jordanian": "JO", "Kazakh": "KZ",
	"Kenyan": "KE", "Kittitian": "KN", "Kosovar": "XK", "Kuwaiti": "KW", "Kyrgyz": "KG", "Lao": "LA", "Latvian": "LV",
	"Lebanese": "LB", "Liberian": "LR", "Libyan": "LY", "Liechtensteiner": "LI", "Lithuanian": "LT",
	"Luxembourgish": "LU", "Macanese": "MO", "Malagasy": "MG", "Malawian": "MW", "Malaysian": "MY", "Maldivian": "MV",
	"Malian": "ML", "Maltese": "MT", "Marshallese": "MH", "Mauritanian": "MR", "Mauritian": "MU", "Mexican": "MX",
	"Micronesian": "FM", "Moldovan": "MD", "Monegasque": "MC", "Mongolian": "MN", "Montenegrin": "ME",
	"Moroccan": "MA", "Mosotho": "LS", "Mozambican": "MZ", "Namibian": "NA", "Nauruan": "NR", "Nepali": "NP",
	"New Zealander": "NZ", "Nicaraguan": "NI", "Nigerian": "NG", "Nigerien": "NE", "North Korean": "KP",
	"North Macedonian": "MK", "Norwegian": "NO", "Omani": "OM", "Pakistani": "PK", "Palauan": "PW",
	"Palestinian": "PS", "Panamanian": "PA", "Papua New Guinean": "PG", "Paraguayan": "PY", "Peruvian": "PE",
	"Polish": "PL", "Portuguese": "PT", "Qatari": "QA", "Romanian": "RO", "Russian": "RU", "Rwandan": "RW",
	"Saint Lucian": "LC", "Salvadoran": "SV", "Samoan": "WS", "San Marinese": "SM", "Santomean": "ST", "Saudi": "SA",
	"Senegalese": "SN", "Serbian": "RS", "Seychellois": "SC", "Sierra Leonean": "SL", "Singaporean": "SG",
	"Slovak": "SK", "Slovenian": "SI", "Solomon Islander": "SB", "Somali": "SO", "South African": "ZA",
	"South Korean": "KR", "South Sudanese": "SS", "Spanish": "ES", "Sri Lankan": "LK", "Sudanese": "SD",
	"Surinamese": "SR", "Swazi": "SZ", "Swedish": "SE", "Swiss": "CH", "Syrian": "SY", "Taiwanese": "TW",
	"Tajik": "TJ", "Tanzanian": "TZ", "Thai": "TH", "Togolese": "TG", "Tongan": "TO", "Trinidadian": "TT",
	"Tunisian": "TN", "Turkish": "TR", "Turkmen": "TM", "Tuvaluan": "TV", "Ugandan": "UG", "Ukrainian": "UA",
	"Uruguayan": "UY", "Uzbek": "UZ", "Vanuatuan": "VU", "Venezuelan": "VE", "Vietnamese": "VN", "Vincentian": "VC",
	"Yemeni": "YE", "Zambian": "ZM", "Zimbabwean": "ZW",
}
