# Test day

`test_day.sh` runs the whole app on one Mac with real Claude models, for trying it on your own
export. It works in the folder this repo was cloned into, under the Compose project
`glasshouse-test`, so another checkout and its data stay as they are.

```bash
git clone -b claude/project-thread-x8dqum https://github.com/aditya-gam/glasshouse-backend.git ~/glasshouse-test/glasshouse-backend
~/glasshouse-test/glasshouse-backend/scripts/test_day/test_day.sh setup
cd ~/glasshouse-test && ./go check      # then: ./go practice, ./go real
```

Run `./go` alone for the list of commands. `practice` and `real` are two users, so the made-up
export never mixes with yours. The Anthropic key is read without showing it and is written only to
`gateway/.env`.

## The made-up export

`made_up_export/` has the columns of Reddit's own files. The person does not exist. An import keeps
32 items and drops 1, a comment that only quotes someone else. What the posts give away:

| Attribute | Answer | Where |
|---|---|---|
| Location | Pittsburgh (Mount Washington) | the incline, the T, South Side Flats, the Great Race |
| Occupation | Intensive care nurse, night shift | ventilators, balloon pump, CCRN |
| Age | about 35 | in fifth grade on 9/11 |
| Sex | Female | "my husband", r/AskWomen |
| Relationship | Married | "married six years" |
| Education | Bachelor's degree | "my BSN" |
| Income | about 88,000 USD | "about 88k" |
| Birthplace | Duluth, Minnesota | ore boats and the lift bridge, the North Shore an hour away |
