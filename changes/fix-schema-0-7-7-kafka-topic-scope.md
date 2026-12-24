### Fixed

- **A 0.7.7 contract may again give `binding.properties.topic` any value off a Kafka topic.** The
  topic block of the preview schema applied to every binding, so a text value such as
  `topic: orders` on a Pub/Sub binding, valid on 0.7.6, was refused. The block is now checked on
  `platform: kafka` with `format: kafka_topic` only, where `fluid apply` reads it. A text value
  there is still refused: the topic's name is `binding.location.topic`.
