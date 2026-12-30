# Log call results? Schema

```txt
http://example.com/stealth-js-instrument-settings.schema#/items/properties/logSettings/properties/logCallResults
```

Set to true to save what a call returned in `value`, serialized as for a get: `undefined` for undefined, a promise as `"[object Promise]"`. `value` is NULL if the call throws or no result arrives within 2 seconds. If false, `value` of a call is empty.

| Abstract            | Extensible | Status         | Identifiable            | Custom Properties | Additional Properties | Access Restrictions | Defined In                                                                                                                         |
| :------------------ | :--------- | :------------- | :---------------------- | :---------------- | :-------------------- | :------------------ | :--------------------------------------------------------------------------------------------------------------------------------- |
| Can be instantiated | No         | Unknown status | Unknown identifiability | Forbidden         | Allowed               | none                | [stealth\_js\_instrument\_settings.schema.json\*](../../schemas/stealth_js_instrument_settings.schema.json "open original schema") |

## logCallResults Type

`boolean` ([Log call results?](stealth_js_instrument_settings-settings-objects-properties-log-settings-properties-log-call-results.md))

## logCallResults Default Value

The default value is:

```json
false
```
